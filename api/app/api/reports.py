"""Authorized document generation: real Excel workbooks and PDF reports.

Every endpoint re-checks ownership/role on the server; the generator itself
never widens data scope.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlmodel import Session

from app.db.models import AgentRun, User
from app.db.session import get_session
from app.deps import get_current_user
from app.services import reports

router = APIRouter(prefix="/reports", tags=["reports"])

XLSX_MEDIA = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@router.get("/usage.xlsx")
def usage_xlsx(
    days: int = Query(default=30, ge=1, le=365),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """Usage workbook: organization-wide for admins, strictly personal for users."""
    content, scope = reports.usage_xlsx(session, user=user, days=days)
    return Response(
        content=content,
        media_type=XLSX_MEDIA,
        headers={
            "Content-Disposition": f'attachment; filename="bohurupi-usage-{days}d.xlsx"',
            "X-Report-Scope": scope,
            "Cache-Control": "no-store",
        },
    )


@router.get("/agent-runs/{run_id}.pdf")
def agent_run_pdf(
    run_id: str,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """PDF execution report for one agent run (owner or admin only)."""
    run = session.get(AgentRun, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
    if user.role != "admin" and run.user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not authorized to view this run")
    content = reports.agent_run_pdf(session, run=run)
    return Response(
        content=content,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="agent-run-{run.id[:8]}.pdf"',
            "Cache-Control": "no-store",
        },
    )
