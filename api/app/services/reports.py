"""Professional document generation: real .xlsx workbooks and PDF reports.

Documents are generated from authorized application data only. Callers are
responsible for scope (an admin sees the organization, a user sees only their
own records); this module never widens a query on its own.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from xml.sax.saxutils import escape

from sqlalchemy import func
from sqlmodel import Session, select

from app.db.models import AgentApproval, AgentRun, AgentStep, UsageEvent, User


def _usage_rows(session: Session, *, scope_user_id: str | None, days: int):
    since = datetime.now(UTC) - timedelta(days=days)
    base = select(
        UsageEvent.type,
        func.date(UsageEvent.created_at).label("day"),  # type: ignore[arg-type]
        func.count(),
        func.coalesce(func.sum(UsageEvent.chars), 0),
        func.coalesce(func.sum(UsageEvent.seconds), 0.0),
    ).where(UsageEvent.created_at >= since)  # type: ignore[arg-type]
    if scope_user_id is not None:
        base = base.where(UsageEvent.user_id == scope_user_id)
    rows = session.exec(
        base.group_by(UsageEvent.type, func.date(UsageEvent.created_at))  # type: ignore[arg-type]
        .order_by(func.date(UsageEvent.created_at), UsageEvent.type)  # type: ignore[arg-type]
    ).all()
    return rows, since


def usage_xlsx(session: Session, *, user: User, days: int = 30) -> tuple[bytes, str]:
    """Multi-sheet, formatted usage workbook. Returns (content, scope_label)."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    is_admin = user.role == "admin"
    scope_label = "Organization" if is_admin else f"User ({user.email})"
    rows, since = _usage_rows(
        session, scope_user_id=None if is_admin else user.id, days=days
    )

    by_type: dict[str, dict[str, float]] = {}
    by_day: dict[str, dict[str, float]] = {}
    totals = {"events": 0, "chars": 0, "seconds": 0.0}
    for ev_type, day, count, chars, seconds in rows:
        t = by_type.setdefault(str(ev_type), {"events": 0, "chars": 0, "seconds": 0.0})
        d = by_day.setdefault(str(day), {"events": 0, "chars": 0, "seconds": 0.0})
        for bucket in (t, d):
            bucket["events"] += int(count)
            bucket["chars"] += int(chars)
            bucket["seconds"] += float(seconds)
        totals["events"] += int(count)
        totals["chars"] += int(chars)
        totals["seconds"] += float(seconds)

    wb = Workbook()
    header_fill = PatternFill("solid", fgColor="111827")
    header_font = Font(color="FFFFFF", bold=True, size=10)
    title_font = Font(bold=True, size=15)
    sub_font = Font(color="6B7280", size=9)
    thin = Side(style="thin", color="D1D5DB")
    border = Border(bottom=thin)

    def _style_header(ws, row: int, cols: int) -> None:
        for c in range(1, cols + 1):
            cell = ws.cell(row=row, column=c)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(vertical="center")

    def _widths(ws, widths: list[int]) -> None:
        for idx, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(idx)].width = w

    # ---- Summary ----
    ws = wb.active
    ws.title = "Summary"
    ws["A1"] = "Bohurupi Usage Report"
    ws["A1"].font = title_font
    ws["A2"] = f"Scope: {scope_label}"
    ws["A2"].font = sub_font
    ws["A3"] = (
        f"Period: last {days} days ({since.strftime('%Y-%m-%d')} to "
        f"{datetime.now(UTC).strftime('%Y-%m-%d')}) | Generated: "
        f"{datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}"
    )
    ws["A3"].font = sub_font

    ws["A5"] = "Metric"
    ws["B5"] = "Total"
    _style_header(ws, 5, 2)
    for i, (label, value) in enumerate(
        [
            ("Events", totals["events"]),
            ("Characters synthesized", totals["chars"]),
            ("Audio seconds", round(totals["seconds"], 2)),
            ("Audio minutes", round(totals["seconds"] / 60, 2)),
        ],
        start=6,
    ):
        ws.cell(row=i, column=1, value=label).border = border
        cell = ws.cell(row=i, column=2, value=value)
        cell.border = border
        if label == "Characters synthesized":
            cell.number_format = "#,##0"
        elif label in ("Audio seconds", "Audio minutes"):
            cell.number_format = "#,##0.00"

    ws["A12"] = "By event type"
    ws["A12"].font = Font(bold=True, size=11)
    ws["A13"], ws["B13"], ws["C13"], ws["D13"] = "Type", "Events", "Characters", "Seconds"
    _style_header(ws, 13, 4)
    for i, (ev_type, bucket) in enumerate(sorted(by_type.items()), start=14):
        ws.cell(row=i, column=1, value=ev_type).border = border
        ws.cell(row=i, column=2, value=bucket["events"]).border = border
        chars_cell = ws.cell(row=i, column=3, value=bucket["chars"])
        chars_cell.number_format = "#,##0"
        chars_cell.border = border
        sec_cell = ws.cell(row=i, column=4, value=round(bucket["seconds"], 2))
        sec_cell.number_format = "#,##0.00"
        sec_cell.border = border
    _widths(ws, [24, 14, 16, 14])

    # ---- By day ----
    ws2 = wb.create_sheet("By day")
    ws2.append(["Date", "Events", "Characters", "Seconds"])
    _style_header(ws2, 1, 4)
    for day, bucket in sorted(by_day.items()):
        ws2.append([day, bucket["events"], bucket["chars"], round(bucket["seconds"], 2)])
    for row in ws2.iter_rows(min_row=2, max_col=4):
        row[2].number_format = "#,##0"
        row[3].number_format = "#,##0.00"
    ws2.freeze_panes = "A2"
    ws2.auto_filter.ref = f"A1:D{max(1, len(by_day) + 1)}"
    _widths(ws2, [14, 10, 14, 12])

    # ---- By type ----
    ws3 = wb.create_sheet("By type")
    ws3.append(["Type", "Events", "Characters", "Seconds"])
    _style_header(ws3, 1, 4)
    for ev_type, bucket in sorted(by_type.items()):
        ws3.append([ev_type, bucket["events"], bucket["chars"], round(bucket["seconds"], 2)])
    for row in ws3.iter_rows(min_row=2, max_col=4):
        row[2].number_format = "#,##0"
        row[3].number_format = "#,##0.00"
    ws3.freeze_panes = "A2"
    _widths(ws3, [16, 10, 14, 12])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), scope_label


def agent_run_pdf(session: Session, *, run: AgentRun) -> bytes:
    """Professional PDF execution report for one agent run."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    steps = session.exec(
        select(AgentStep).where(AgentStep.run_id == run.id).order_by(AgentStep.step_index.asc())  # type: ignore[union-attr]
    ).all()
    approvals = session.exec(select(AgentApproval).where(AgentApproval.run_id == run.id)).all()
    requester = session.get(User, run.user_id)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=f"Agent Run {run.id[:8]}",
        author="Bohurupi",
    )
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=styles["Heading1"], fontSize=17, spaceAfter=2)
    sub = ParagraphStyle(
        "sub", parent=styles["Normal"], fontSize=8.5, textColor=colors.HexColor("#6B7280")
    )
    h2 = ParagraphStyle("h2", parent=styles["Heading2"], fontSize=11, spaceBefore=10, spaceAfter=4)
    body = ParagraphStyle("body", parent=styles["Normal"], fontSize=8.5, leading=11.5)
    mono = ParagraphStyle("mono", parent=body, fontName="Courier", fontSize=7.5, leading=9.5)

    def _footer(canvas, _doc) -> None:
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.HexColor("#9CA3AF"))
        canvas.drawString(18 * mm, 9 * mm, f"Bohurupi · agent run {run.id}")
        canvas.drawRightString(A4[0] - 18 * mm, 9 * mm, f"Page {canvas.getPageNumber()}")
        canvas.restoreState()

    story = [
        Paragraph("Agent Execution Report", h1),
        Paragraph(
            f"Run <b>{escape(run.id)}</b> · Agent <b>{escape(run.agent_slug)}</b> · "
            f"Status <b>{escape(run.status)}</b> · Mode {escape(run.autonomy_mode)}",
            sub,
        ),
        Paragraph(
            f"Requested by {escape(requester.email if requester else run.user_id)} "
            f"({escape(run.user_role)}) · Created {run.created_at.strftime('%Y-%m-%d %H:%M UTC')}"
            f" · Finished "
            f"{run.finished_at.strftime('%Y-%m-%d %H:%M UTC') if run.finished_at else 'in progress'}",  # noqa: E501
            sub,
        ),
        Spacer(1, 6),
        Paragraph("Goal", h2),
        Paragraph(escape(run.goal), body),
        Paragraph("Understood intent", h2),
        Paragraph(escape(run.understood_intent or "—"), body),
    ]

    metrics = [
        ["Tokens", "Estimated cost (USD)", "Model", "Retries"],
        [
            str(run.tokens_used or 0),
            f"${(run.cost_usd or 0.0):.6f}",
            escape(run.model_used or "deterministic"),
            str(run.retry_count or 0),
        ],
    ]
    mt = Table(metrics, colWidths=[38 * mm, 45 * mm, 55 * mm, 20 * mm])
    mt.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#111827")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#E5E7EB")),
            ]
        )
    )
    story += [Paragraph("Execution metrics", h2), mt]

    if run.error:
        story += [Paragraph("Error", h2), Paragraph(escape(run.error), body)]

    story.append(Paragraph("Outcome", h2))
    summary = run.result_summary or "No summary produced."
    for para in summary.split("\n")[:40]:
        if para.strip():
            story.append(Paragraph(escape(para), body))

    story.append(Paragraph("Accessed resources", h2))
    story.append(
        Paragraph(
            escape(", ".join(run.accessed_resources or [])) or "None", body
        )
    )

    story.append(Paragraph(f"Execution trace ({len(steps)} steps)", h2))
    if steps:
        trace = [["#", "Tool / step", "Agent", "Status", "ms"]]
        for s in steps:
            trace.append(
                [
                    str(s.step_index + 1),
                    Paragraph(escape(s.tool_name or s.step_type), mono),
                    Paragraph(escape(s.agent_slug), mono),
                    escape(s.status),
                    str(s.duration_ms),
                ]
            )
        tt = Table(trace, colWidths=[8 * mm, 72 * mm, 40 * mm, 24 * mm, 14 * mm], repeatRows=1)
        tt.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#111827")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("FONTSIZE", (0, 0), (-1, -1), 7.5),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#E5E7EB")),
                    (
                        "ROWBACKGROUNDS",
                        (0, 1),
                        (-1, -1),
                        [colors.white, colors.HexColor("#F9FAFB")],
                    ),
                ]
            )
        )
        story.append(tt)
    else:
        story.append(Paragraph("No steps recorded.", body))

    story.append(Paragraph("Approvals", h2))
    if approvals:
        appr = [["Tool", "Status", "Required role", "Note"]]
        for a in approvals:
            appr.append(
                [
                    Paragraph(escape(a.tool_name), mono),
                    escape(a.status),
                    escape(a.required_role),
                    Paragraph(escape(a.decision_note or "—"), mono),
                ]
            )
        at = Table(appr, colWidths=[45 * mm, 25 * mm, 30 * mm, 58 * mm], repeatRows=1)
        at.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#111827")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("FONTSIZE", (0, 0), (-1, -1), 7.5),
                    ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#E5E7EB")),
                ]
            )
        )
        story.append(at)
    else:
        story.append(Paragraph("No approvals requested.", body))

    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buf.getvalue()
