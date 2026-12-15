"""Professional Small Business Job Manager Excel (.xlsx) generator.

Generates TWO customer-ready files in one call:
1. ``blank`` — clean template ready for the buyer to use immediately.
2. ``worked_example`` — pre-filled with realistic fictional UK sole-trader
   clients, quotes, jobs, deposits, partial payments, and an overdue example.
"""

from datetime import date, timedelta
from io import BytesIO
from typing import Any

import openpyxl
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from app.deliverables.qa import validate_excel_job_manager_bytes
from app.deliverables.registry import GeneratedFile

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# Cohesive executive palette
_NAVY = "1B365D"
_ACCENT_BLUE = "2B6CB0"
_LIGHT_BG = "EDF2F7"
_ZEBRA_BG = "F7FAFC"
_WHITE = "FFFFFF"
_BORDER_GRAY = "CBD5E0"
_GREEN_BG = "C6F6D5"
_GREEN_TEXT = "22543D"
_AMBER_BG = "FEFCBF"
_AMBER_TEXT = "744210"
_RED_BG = "FED7D7"
_RED_TEXT = "822727"
_BLUE_BG = "BEE3F8"
_BLUE_TEXT = "2A4365"

_THIN_SIDE = Side(style="thin", color=_BORDER_GRAY)
_CELL_BORDER = Border(left=_THIN_SIDE, right=_THIN_SIDE, top=_THIN_SIDE, bottom=_THIN_SIDE)

_HEADER_FONT = Font(name="Calibri", size=11, bold=True, color=_WHITE)
_HEADER_FILL = PatternFill("solid", fgColor=_NAVY)
_SUBHEADER_FONT = Font(name="Calibri", size=12, bold=True, color=_NAVY)
_TITLE_FONT = Font(name="Calibri", size=16, bold=True, color=_NAVY)
_BODY_FONT = Font(name="Calibri", size=10, color="1A202C")
_BOLD_FONT = Font(name="Calibri", size=10, bold=True, color="1A202C")
_KPI_VALUE_FONT = Font(name="Calibri", size=15, bold=True, color=_ACCENT_BLUE)
_ZEBRA_FILL = PatternFill("solid", fgColor=_ZEBRA_BG)
_CARD_FILL = PatternFill("solid", fgColor=_LIGHT_BG)

_DATA_ROWS = 40


def _currency_fmt(currency: str) -> str:
    symbols = {"GBP": "£", "USD": "$", "EUR": "€"}
    sym = symbols.get(currency.upper(), f"{currency.upper()} ")
    return f"{sym}#,##0.00"


def _style_table_header(ws, headers: list[str], widths: list[int]) -> None:
    ws.row_dimensions[1].height = 28
    for idx, (label, width) in enumerate(zip(headers, widths), start=1):
        cell = ws.cell(row=1, column=idx, value=label)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = _CELL_BORDER
        ws.column_dimensions[get_column_letter(idx)].width = width
    ws.freeze_panes = "A2"


def _style_data_grid(ws, num_cols: int, max_row: int) -> None:
    for r in range(2, max_row + 1):
        ws.row_dimensions[r].height = 22
        is_zebra = r % 2 == 1
        for c in range(1, num_cols + 1):
            cell = ws.cell(row=r, column=c)
            cell.font = _BODY_FONT
            cell.border = _CELL_BORDER
            cell.alignment = Alignment(vertical="center")
            if is_zebra:
                cell.fill = _ZEBRA_FILL


def _build_workbook(*, title: str, currency: str, worked_example: bool) -> bytes:
    wb = openpyxl.Workbook()
    cur_fmt = _currency_fmt(currency)
    today = date(2026, 12, 15)

    # ------------------------------------------------------------------
    # 1. Start Here & Settings
    # ------------------------------------------------------------------
    ws_start = wb.active
    ws_start.title = "Start Here & Settings"
    ws_start.views.sheetView[0].showGridLines = True

    ws_start["B2"] = title
    ws_start["B2"].font = _TITLE_FONT
    ws_start["B3"] = (
        "Worked Example Edition (fictional sample data included)"
        if worked_example
        else "Blank Template Edition (ready for your business)"
    )
    ws_start["B3"].font = Font(name="Calibri", size=11, italic=True, color=_ACCENT_BLUE)

    ws_start["B5"] = "Business Settings"
    ws_start["B5"].font = _SUBHEADER_FONT

    settings_rows = [
        ("Business Name", "Bright & Tidy Services (Sample)" if worked_example else "Your Business Name"),
        ("VAT Registered? (Yes / No)", "Yes" if worked_example else "No"),
        ("VAT Rate", 0.20),
        ("Default Payment Terms (Days)", 14),
        ("Currency Code", currency.upper()),
    ]
    for offset, (label, val) in enumerate(settings_rows, start=6):
        lbl_cell = ws_start.cell(row=offset, column=2, value=label)
        val_cell = ws_start.cell(row=offset, column=3, value=val)
        lbl_cell.font = _BOLD_FONT
        lbl_cell.fill = _CARD_FILL
        lbl_cell.border = _CELL_BORDER
        val_cell.font = _BODY_FONT
        val_cell.border = _CELL_BORDER
        if label == "VAT Rate":
            val_cell.number_format = "0.0%"

    vat_dv = DataValidation(type="list", formula1='"Yes,No"', allow_blank=False)
    ws_start.add_data_validation(vat_dv)
    vat_dv.add("C7")

    # Quick-start instructions
    ws_start["B12"] = "Quick-Start Guide (5 Steps)"
    ws_start["B12"].font = _SUBHEADER_FONT
    steps = [
        "1. Update your Business Name, VAT status (Yes/No), and VAT Rate in cells C6:C10 above.",
        "2. Add customers once on the Clients tab (including repeat-visit frequency & site notes).",
        "3. Create customer quotes on the Quotes tab — Subtotal, VAT, and Total calculate automatically.",
        "4. Log booked work on the Jobs tab to track schedule, recurring jobs, materials, and job profit.",
        "5. Record deposits & payments on Invoices & Payments — unpaid and OVERDUE invoices highlight automatically on Dashboard.",
    ]
    for idx, step in enumerate(steps, start=13):
        c = ws_start.cell(row=idx, column=2, value=step)
        c.font = _BODY_FONT

    # Editable dropdown lists in columns E..H
    ws_start["E5"] = "Editable Dropdown Lists"
    ws_start["E5"].font = _SUBHEADER_FONT
    dropdown_lists = {
        5: ("Service Types", ["Cleaning", "Gardening", "Mobile Detailing", "Handyman", "Dog Grooming", "General Service"]),
        6: ("Quote Status", ["Draft", "Sent", "Accepted", "Declined", "Expired"]),
        7: ("Job Status", ["Scheduled", "In Progress", "Completed", "Cancelled"]),
        8: ("Repeat Frequency", ["One-Off", "Weekly", "Fortnightly", "Monthly", "Seasonal"]),
    }
    for col_idx, (hdr, items) in dropdown_lists.items():
        h_cell = ws_start.cell(row=6, column=col_idx, value=hdr)
        h_cell.font = _HEADER_FONT
        h_cell.fill = _HEADER_FILL
        h_cell.border = _CELL_BORDER
        for r_off, item in enumerate(items, start=7):
            cell = ws_start.cell(row=r_off, column=col_idx, value=item)
            cell.font = _BODY_FONT
            cell.border = _CELL_BORDER

    for col_letter, width in [("A", 3), ("B", 42), ("C", 30), ("D", 4), ("E", 20), ("F", 16), ("G", 16), ("H", 18)]:
        ws_start.column_dimensions[col_letter].width = width

    # ------------------------------------------------------------------
    # 2. Clients
    # ------------------------------------------------------------------
    ws_clients = wb.create_sheet("Clients")
    _style_table_header(
        ws_clients,
        [
            "Client ID",
            "Client Name",
            "Phone",
            "Email",
            "Address / Postcode",
            "Repeat Frequency",
            "Service Notes",
            "Jobs Count",
            "Total Invoiced",
            "Balance Due",
        ],
        [12, 24, 16, 26, 28, 18, 30, 13, 16, 16],
    )
    _style_data_grid(ws_clients, 10, _DATA_ROWS + 1)

    freq_dv = DataValidation(
        type="list", formula1="='Start Here & Settings'!$H$7:$H$11", allow_blank=True
    )
    ws_clients.add_data_validation(freq_dv)
    freq_dv.add(f"F2:F{_DATA_ROWS + 1}")

    for r in range(2, _DATA_ROWS + 2):
        ws_clients[f"H{r}"] = f'=IF(B{r}="","",COUNTIF(Jobs!$D$2:$D${_DATA_ROWS + 1},B{r}))'
        ws_clients[f"I{r}"] = f'=IF(B{r}="","",SUMIF(\'Invoices & Payments\'!$C$2:$C${_DATA_ROWS + 1},B{r},\'Invoices & Payments\'!$F$2:$F${_DATA_ROWS + 1}))'
        ws_clients[f"J{r}"] = f'=IF(B{r}="","",SUMIF(\'Invoices & Payments\'!$C$2:$C${_DATA_ROWS + 1},B{r},\'Invoices & Payments\'!$I$2:$I${_DATA_ROWS + 1}))'
        ws_clients[f"I{r}"].number_format = cur_fmt
        ws_clients[f"J{r}"].number_format = cur_fmt

    # ------------------------------------------------------------------
    # 3. Quotes
    # ------------------------------------------------------------------
    ws_quotes = wb.create_sheet("Quotes")
    _style_table_header(
        ws_quotes,
        [
            "Quote ID",
            "Quote Date",
            "Client Name",
            "Service Type",
            "Labour",
            "Materials",
            "Add-Ons",
            "Subtotal",
            "VAT",
            "Quote Total",
            "Quote Status",
            "Chase Date",
            "Notes",
        ],
        [12, 13, 24, 18, 13, 13, 13, 14, 13, 15, 16, 13, 28],
    )
    _style_data_grid(ws_quotes, 13, _DATA_ROWS + 1)

    service_dv = DataValidation(
        type="list", formula1="='Start Here & Settings'!$E$7:$E$12", allow_blank=True
    )
    qstatus_dv = DataValidation(
        type="list", formula1="='Start Here & Settings'!$F$7:$F$11", allow_blank=True
    )
    ws_quotes.add_data_validation(service_dv)
    ws_quotes.add_data_validation(qstatus_dv)
    service_dv.add(f"D2:D{_DATA_ROWS + 1}")
    qstatus_dv.add(f"K2:K{_DATA_ROWS + 1}")

    for r in range(2, _DATA_ROWS + 2):
        ws_quotes[f"H{r}"] = f'=IF(COUNTA(E{r}:G{r})=0,"",SUM(E{r}:G{r}))'
        ws_quotes[f"I{r}"] = (
            f'=IF(H{r}="","",IF(\'Start Here & Settings\'!$C$7="Yes",'
            f"ROUND(H{r}*'Start Here & Settings'!$C$8,2),0))"
        )
        ws_quotes[f"J{r}"] = f'=IF(H{r}="","",H{r}+I{r})'
        ws_quotes[f"B{r}"].number_format = "yyyy-mm-dd"
        ws_quotes[f"L{r}"].number_format = "yyyy-mm-dd"
        for col in ("E", "F", "G", "H", "I", "J"):
            ws_quotes[f"{col}{r}"].number_format = cur_fmt

    ws_quotes.conditional_formatting.add(
        f"K2:K{_DATA_ROWS + 1}",
        CellIsRule(
            operator="equal",
            formula=['"Accepted"'],
            fill=PatternFill("solid", fgColor=_GREEN_BG),
            font=Font(name="Calibri", size=10, bold=True, color=_GREEN_TEXT),
        ),
    )
    ws_quotes.conditional_formatting.add(
        f"K2:K{_DATA_ROWS + 1}",
        CellIsRule(
            operator="equal",
            formula=['"Sent"'],
            fill=PatternFill("solid", fgColor=_AMBER_BG),
            font=Font(name="Calibri", size=10, bold=True, color=_AMBER_TEXT),
        ),
    )

    # ------------------------------------------------------------------
    # 4. Jobs
    # ------------------------------------------------------------------
    ws_jobs = wb.create_sheet("Jobs")
    _style_table_header(
        ws_jobs,
        [
            "Job ID",
            "Quote ID",
            "Job Date",
            "Client Name",
            "Service Type",
            "Repeat Frequency",
            "Job Status",
            "Job Price",
            "Materials Cost",
            "Est. Job Profit",
            "Job Notes",
        ],
        [12, 12, 13, 24, 18, 18, 15, 14, 15, 15, 30],
    )
    _style_data_grid(ws_jobs, 11, _DATA_ROWS + 1)

    j_service_dv = DataValidation(
        type="list", formula1="='Start Here & Settings'!$E$7:$E$12", allow_blank=True
    )
    j_freq_dv = DataValidation(
        type="list", formula1="='Start Here & Settings'!$H$7:$H$11", allow_blank=True
    )
    j_status_dv = DataValidation(
        type="list", formula1="='Start Here & Settings'!$G$7:$G$10", allow_blank=True
    )
    ws_jobs.add_data_validation(j_service_dv)
    ws_jobs.add_data_validation(j_freq_dv)
    ws_jobs.add_data_validation(j_status_dv)
    j_service_dv.add(f"E2:E{_DATA_ROWS + 1}")
    j_freq_dv.add(f"F2:F{_DATA_ROWS + 1}")
    j_status_dv.add(f"G2:G{_DATA_ROWS + 1}")

    for r in range(2, _DATA_ROWS + 2):
        ws_jobs[f"J{r}"] = f'=IF(H{r}="","",H{r}-N(I{r}))'
        ws_jobs[f"C{r}"].number_format = "yyyy-mm-dd"
        for col in ("H", "I", "J"):
            ws_jobs[f"{col}{r}"].number_format = cur_fmt

    ws_jobs.conditional_formatting.add(
        f"G2:G{_DATA_ROWS + 1}",
        CellIsRule(
            operator="equal",
            formula=['"Completed"'],
            fill=PatternFill("solid", fgColor=_GREEN_BG),
            font=Font(name="Calibri", size=10, bold=True, color=_GREEN_TEXT),
        ),
    )
    ws_jobs.conditional_formatting.add(
        f"G2:G{_DATA_ROWS + 1}",
        CellIsRule(
            operator="equal",
            formula=['"Scheduled"'],
            fill=PatternFill("solid", fgColor=_BLUE_BG),
            font=Font(name="Calibri", size=10, bold=True, color=_BLUE_TEXT),
        ),
    )

    # ------------------------------------------------------------------
    # 5. Invoices & Payments
    # ------------------------------------------------------------------
    ws_inv = wb.create_sheet("Invoices & Payments")
    _style_table_header(
        ws_inv,
        [
            "Invoice #",
            "Job ID",
            "Client Name",
            "Issue Date",
            "Due Date",
            "Invoice Total",
            "Deposit Paid",
            "Additional Paid",
            "Amount Outstanding",
            "Payment Status",
            "Payment Method",
        ],
        [13, 12, 24, 13, 13, 15, 14, 15, 18, 16, 18],
    )
    _style_data_grid(ws_inv, 11, _DATA_ROWS + 1)

    for r in range(2, _DATA_ROWS + 2):
        ws_inv[f"I{r}"] = f'=IF(F{r}="","",MAX(0,F{r}-N(G{r})-N(H{r})))'
        ws_inv[f"J{r}"] = (
            f'=IF(F{r}="","",IF(I{r}<=0,"Paid",'
            f'IF(AND(E{r}<>"",E{r}<TODAY()),"OVERDUE",'
            f'IF(N(G{r})+N(H{r})>0,"Part-Paid","Unpaid"))))'
        )
        ws_inv[f"D{r}"].number_format = "yyyy-mm-dd"
        ws_inv[f"E{r}"].number_format = "yyyy-mm-dd"
        for col in ("F", "G", "H", "I"):
            ws_inv[f"{col}{r}"].number_format = cur_fmt

    ws_inv.conditional_formatting.add(
        f"J2:J{_DATA_ROWS + 1}",
        CellIsRule(
            operator="equal",
            formula=['"OVERDUE"'],
            fill=PatternFill("solid", fgColor=_RED_BG),
            font=Font(name="Calibri", size=10, bold=True, color=_RED_TEXT),
        ),
    )
    ws_inv.conditional_formatting.add(
        f"J2:J{_DATA_ROWS + 1}",
        CellIsRule(
            operator="equal",
            formula=['"Paid"'],
            fill=PatternFill("solid", fgColor=_GREEN_BG),
            font=Font(name="Calibri", size=10, bold=True, color=_GREEN_TEXT),
        ),
    )
    ws_inv.conditional_formatting.add(
        f"J2:J{_DATA_ROWS + 1}",
        CellIsRule(
            operator="equal",
            formula=['"Part-Paid"'],
            fill=PatternFill("solid", fgColor=_AMBER_BG),
            font=Font(name="Calibri", size=10, bold=True, color=_AMBER_TEXT),
        ),
    )

    # ------------------------------------------------------------------
    # 6. Dashboard (100% live formulas)
    # ------------------------------------------------------------------
    ws_dash = wb.create_sheet("Dashboard")
    ws_dash["B2"] = f"{title} — Live Dashboard"
    ws_dash["B2"].font = _TITLE_FONT
    ws_dash["B3"] = "All figures update automatically from Quotes, Jobs, and Invoices & Payments."
    ws_dash["B3"].font = Font(name="Calibri", size=10, italic=True, color="4A5568")

    kpis = [
        ("Total Invoiced", f"=SUM('Invoices & Payments'!F2:F{_DATA_ROWS + 1})", cur_fmt),
        ("Total Collected (Deposits + Paid)", f"=SUM('Invoices & Payments'!G2:G{_DATA_ROWS + 1})+SUM('Invoices & Payments'!H2:H{_DATA_ROWS + 1})", cur_fmt),
        ("Outstanding Balance", f"=SUM('Invoices & Payments'!I2:I{_DATA_ROWS + 1})", cur_fmt),
        ("Overdue Invoices", f'=COUNTIF(\'Invoices & Payments\'!J2:J{_DATA_ROWS + 1},"OVERDUE")', "0"),
        ("Quotes Awaiting Response", f'=COUNTIF(Quotes!K2:K{_DATA_ROWS + 1},"Sent")', "0"),
        ("Scheduled Jobs", f'=COUNTIF(Jobs!G2:G{_DATA_ROWS + 1},"Scheduled")', "0"),
        ("Completed Jobs", f'=COUNTIF(Jobs!G2:G{_DATA_ROWS + 1},"Completed")', "0"),
        ("Estimated Job Profit", f"=SUM(Jobs!J2:J{_DATA_ROWS + 1})", cur_fmt),
    ]
    ws_dash["B5"] = "Key Business Metrics"
    ws_dash["B5"].font = _SUBHEADER_FONT
    for idx, (label, formula, num_fmt) in enumerate(kpis, start=6):
        l_cell = ws_dash.cell(row=idx, column=2, value=label)
        v_cell = ws_dash.cell(row=idx, column=3, value=formula)
        l_cell.font = _BOLD_FONT
        l_cell.fill = _CARD_FILL
        l_cell.border = _CELL_BORDER
        v_cell.font = _KPI_VALUE_FONT
        v_cell.border = _CELL_BORDER
        v_cell.number_format = num_fmt
        ws_dash.row_dimensions[idx].height = 24

    # Service breakdown table
    ws_dash["E5"] = "Revenue & Jobs by Service Type"
    ws_dash["E5"].font = _SUBHEADER_FONT
    for col_i, hdr in enumerate(["Service Type", "Jobs Count", "Total Job Value"], start=5):
        h = ws_dash.cell(row=6, column=col_i, value=hdr)
        h.font = _HEADER_FONT
        h.fill = _HEADER_FILL
        h.border = _CELL_BORDER

    services = ["Cleaning", "Gardening", "Mobile Detailing", "Handyman", "Dog Grooming", "General Service"]
    for idx, svc in enumerate(services, start=7):
        s_cell = ws_dash.cell(row=idx, column=5, value=svc)
        c_cell = ws_dash.cell(row=idx, column=6, value=f'=COUNTIF(Jobs!$E$2:$E${_DATA_ROWS + 1},E{idx})')
        v_cell = ws_dash.cell(row=idx, column=7, value=f'=SUMIF(Jobs!$E$2:$E${_DATA_ROWS + 1},E{idx},Jobs!$H$2:$H${_DATA_ROWS + 1})')
        for cell in (s_cell, c_cell, v_cell):
            cell.font = _BODY_FONT
            cell.border = _CELL_BORDER
        v_cell.number_format = cur_fmt

    for col_l, w in [("A", 3), ("B", 34), ("C", 20), ("D", 4), ("E", 22), ("F", 14), ("G", 18)]:
        ws_dash.column_dimensions[col_l].width = w

    # ------------------------------------------------------------------
    # Populate fictional UK sole-trader sample data for worked_example
    # ------------------------------------------------------------------
    if worked_example:
        sample_clients = [
            ("CL-001", "Sarah Patel", "07700 900121", "sarah.patel@example.co.uk", "14 Oak Lane, Leeds LS1", "Fortnightly", "3-bed semi, key safe code on file"),
            ("CL-002", "Mark Evans", "07700 900245", "mark.evans@example.co.uk", "8 Meadow Close, Bristol BS8", "Monthly", "Large back lawn + hedge trim"),
            ("CL-003", "Chloe Brooks", "07700 900378", "chloe.b@example.co.uk", "22 High Street, York YO1", "One-Off", "SUV full interior & ceramic valet"),
            ("CL-004", "David Wright", "07700 900490", "d.wright@example.co.uk", "5 Station Rd, Derby DE1", "One-Off", "Shelf fitting + garden gate repair"),
            ("CL-005", "Hannah Reid", "07700 900512", "hannah.reid@example.co.uk", "31 Park Ave, Bath BA1", "Monthly", "Cockapoo 'Biscuit' — full groom"),
        ]
        for r_idx, row_vals in enumerate(sample_clients, start=2):
            for c_idx, val in enumerate(row_vals, start=1):
                ws_clients.cell(row=r_idx, column=c_idx, value=val)

        sample_quotes = [
            ("Q-101", today - timedelta(days=20), "Sarah Patel", "Cleaning", 85.00, 10.00, 15.00, "Accepted", today - timedelta(days=18), "Fortnightly deep clean"),
            ("Q-102", today - timedelta(days=12), "Mark Evans", "Gardening", 120.00, 30.00, 0.00, "Accepted", today - timedelta(days=10), "Autumn tidy & waste removal"),
            ("Q-103", today - timedelta(days=5), "Chloe Brooks", "Mobile Detailing", 110.00, 25.00, 20.00, "Sent", today + timedelta(days=2), "Awaiting confirmation"),
            ("Q-104", today - timedelta(days=18), "David Wright", "Handyman", 140.00, 45.00, 0.00, "Accepted", today - timedelta(days=16), "Gate hinge + shelving"),
            ("Q-105", today - timedelta(days=3), "Hannah Reid", "Dog Grooming", 45.00, 5.00, 10.00, "Accepted", today - timedelta(days=2), "Full groom + nail clip"),
        ]
        for r_idx, (qid, qdate, cname, svc, lab, mat, add, st, chase, note) in enumerate(sample_quotes, start=2):
            ws_quotes.cell(row=r_idx, column=1, value=qid)
            ws_quotes.cell(row=r_idx, column=2, value=qdate)
            ws_quotes.cell(row=r_idx, column=3, value=cname)
            ws_quotes.cell(row=r_idx, column=4, value=svc)
            ws_quotes.cell(row=r_idx, column=5, value=lab)
            ws_quotes.cell(row=r_idx, column=6, value=mat)
            ws_quotes.cell(row=r_idx, column=7, value=add)
            ws_quotes.cell(row=r_idx, column=11, value=st)
            ws_quotes.cell(row=r_idx, column=12, value=chase)
            ws_quotes.cell(row=r_idx, column=13, value=note)

        sample_jobs = [
            ("JOB-001", "Q-101", today - timedelta(days=14), "Sarah Patel", "Cleaning", "Fortnightly", "Completed", 132.00, 10.00, "Completed on time"),
            ("JOB-002", "Q-102", today - timedelta(days=8), "Mark Evans", "Gardening", "Monthly", "Completed", 180.00, 30.00, "Green waste cleared"),
            ("JOB-003", "Q-104", today - timedelta(days=16), "David Wright", "Handyman", "One-Off", "Completed", 222.00, 45.00, "Client happy"),
            ("JOB-004", "Q-105", today + timedelta(days=3), "Hannah Reid", "Dog Grooming", "Monthly", "Scheduled", 72.00, 5.00, "Morning slot 09:30"),
        ]
        for r_idx, (jid, qid, jdate, cname, svc, freq, st, price, mat, note) in enumerate(sample_jobs, start=2):
            ws_jobs.cell(row=r_idx, column=1, value=jid)
            ws_jobs.cell(row=r_idx, column=2, value=qid)
            ws_jobs.cell(row=r_idx, column=3, value=jdate)
            ws_jobs.cell(row=r_idx, column=4, value=cname)
            ws_jobs.cell(row=r_idx, column=5, value=svc)
            ws_jobs.cell(row=r_idx, column=6, value=freq)
            ws_jobs.cell(row=r_idx, column=7, value=st)
            ws_jobs.cell(row=r_idx, column=8, value=price)
            ws_jobs.cell(row=r_idx, column=9, value=mat)
            ws_jobs.cell(row=r_idx, column=11, value=note)

        sample_invoices = [
            # Paid in full
            ("INV-1001", "JOB-001", "Sarah Patel", today - timedelta(days=14), today, 132.00, 32.00, 100.00, "Bank Transfer"),
            # Part-paid, not yet overdue
            ("INV-1002", "JOB-002", "Mark Evans", today - timedelta(days=8), today + timedelta(days=6), 180.00, 60.00, 0.00, "Card"),
            # Overdue with partial deposit
            ("INV-1003", "JOB-003", "David Wright", today - timedelta(days=16), today - timedelta(days=2), 222.00, 50.00, 0.00, "Bank Transfer"),
        ]
        for r_idx, (inv_no, jid, cname, idate, ddate, tot, dep, paid, method) in enumerate(sample_invoices, start=2):
            ws_inv.cell(row=r_idx, column=1, value=inv_no)
            ws_inv.cell(row=r_idx, column=2, value=jid)
            ws_inv.cell(row=r_idx, column=3, value=cname)
            ws_inv.cell(row=r_idx, column=4, value=idate)
            ws_inv.cell(row=r_idx, column=5, value=ddate)
            ws_inv.cell(row=r_idx, column=6, value=tot)
            ws_inv.cell(row=r_idx, column=7, value=dep)
            ws_inv.cell(row=r_idx, column=8, value=paid)
            ws_inv.cell(row=r_idx, column=11, value=method)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


class ExcelJobManagerGenerator:
    key: str = "excel_job_manager"
    label: str = "Small Business Job Manager (Excel .xlsx)"
    description: str = (
        "Generates both a clean Blank Template and a Worked-Example Excel workbook "
        "with Clients, Quotes (VAT On/Off), Jobs, Invoices & Payments (deposits, "
        "part-payments, OVERDUE alerts), and a live formula Dashboard."
    )

    def generate(self, context: dict[str, Any]) -> list[GeneratedFile]:
        title = str(context.get("title") or "Small Business Job Manager").strip()[:160]
        currency = str(context.get("currency") or "GBP").upper()[:3]
        recommended_price = context.get("recommended_price")

        slug = "".join(ch if ch.isalnum() else "_" for ch in title.lower()).strip("_") or "job_manager"
        meta_base = {
            "currency": currency,
            "recommended_price": str(recommended_price) if recommended_price is not None else None,
        }

        blank_bytes = _build_workbook(title=title, currency=currency, worked_example=False)
        example_bytes = _build_workbook(title=title, currency=currency, worked_example=True)

        return [
            GeneratedFile(
                variant="blank",
                title=f"{title} — Blank Template",
                file_name=f"{slug}_blank.xlsx",
                mime_type=XLSX_MIME,
                content_bytes=blank_bytes,
                metadata={**meta_base, "edition": "blank"},
            ),
            GeneratedFile(
                variant="worked_example",
                title=f"{title} — Worked Example",
                file_name=f"{slug}_worked_example.xlsx",
                mime_type=XLSX_MIME,
                content_bytes=example_bytes,
                metadata={**meta_base, "edition": "worked_example"},
            ),
        ]

    def validate(self, generated: GeneratedFile) -> dict[str, Any]:
        return validate_excel_job_manager_bytes(
            generated.content_bytes, variant=generated.variant
        )
