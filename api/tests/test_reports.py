"""Document generation tests: real .xlsx and .pdf content, scoped by RBAC.

Workbooks are re-opened with openpyxl and PDFs with pypdf, so a passing test
means the bytes are genuine, parseable business documents with the right data.
"""

from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine
from sqlmodel.pool import StaticPool

from app.db.models import AgentRun, UsageEvent, User
from app.db.session import get_session
from app.main import create_app
from app.security import create_access_token, hash_password


def _auth(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user.id, user.role)}"}


@pytest.fixture
def report_env(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr("app.agents.llm_engine.llm_ready", lambda: False)

    app = create_app()

    def override():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = override

    with Session(engine) as session:
        admin = User(
            email="r-admin@test.local", password_hash=hash_password("x"), role="admin"
        )
        alice = User(
            email="r-alice@test.local", password_hash=hash_password("x"), role="user"
        )
        bob = User(email="r-bob@test.local", password_hash=hash_password("x"), role="user")
        session.add_all([admin, alice, bob])
        session.commit()
        for u in (admin, alice, bob):
            session.refresh(u)
        session.add(UsageEvent(user_id=alice.id, type="tts", chars=120, seconds=5.0))
        session.add(UsageEvent(user_id=bob.id, type="tts", chars=9999, seconds=300.0))
        session.add(UsageEvent(user_id=alice.id, type="llm", chars=50, seconds=0.0))
        run = AgentRun(
            agent_slug="assistant",
            user_id=alice.id,
            user_role="user",
            goal="Prepare my daily briefing",
            understood_intent="Personal Executive Assistant: Prepare my daily briefing",
            status="completed",
            result_summary="Briefing prepared from verified records.",
        )
        session.add(run)
        session.commit()
        session.refresh(run)

        # Capture plain values while the session is still open: ORM rows detach
        # (and expire) once it closes.
        from types import SimpleNamespace

        def principal(u: User) -> SimpleNamespace:
            return SimpleNamespace(id=u.id, role=u.role, email=u.email)

        principals = (principal(admin), principal(alice), principal(bob))
        run_id = run.id

    client = TestClient(app)
    yield client, engine, *principals, run_id
    app.dependency_overrides.clear()


def test_usage_xlsx_is_real_and_user_scoped(report_env):
    from openpyxl import load_workbook

    client, _, _, alice, _, _ = report_env
    r = client.get("/reports/usage.xlsx?days=30", headers=_auth(alice))
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert "attachment" in r.headers["content-disposition"]
    assert r.content[:2] == b"PK"  # real zip-based xlsx, not CSV renamed
    assert alice.email in r.headers["x-report-scope"]

    wb = load_workbook(BytesIO(r.content))
    assert wb.sheetnames == ["Summary", "By day", "By type"]
    summary = wb["Summary"]
    assert summary["A1"].value == "Bohurupi Usage Report"
    rows = {
        summary.cell(row=i, column=1).value: summary.cell(row=i, column=2).value
        for i in range(6, 10)
    }
    assert rows["Events"] == 2
    assert rows["Characters synthesized"] == 170  # 120 + 50, never bob's 9999

    # bob's records must not leak into alice's workbook
    all_values = [c.value for ws in wb for row in ws.iter_rows() for c in row]
    assert 9999 not in all_values


def test_usage_xlsx_admin_gets_organization_scope(report_env):
    from openpyxl import load_workbook

    client, _, admin, _, _, _ = report_env
    r = client.get("/reports/usage.xlsx?days=30", headers=_auth(admin))
    assert r.status_code == 200
    assert "Organization" in r.headers["x-report-scope"]
    wb = load_workbook(BytesIO(r.content))
    summary = wb["Summary"]
    chars = summary.cell(row=7, column=2).value
    assert chars == 120 + 9999 + 50


def test_agent_run_pdf_is_real_and_contains_run_data(report_env):
    from pypdf import PdfReader

    client, _, _, alice, _, run_id = report_env
    r = client.get(f"/reports/agent-runs/{run_id}.pdf", headers=_auth(alice))
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/pdf"
    assert r.content[:5] == b"%PDF-"

    reader = PdfReader(BytesIO(r.content))
    assert len(reader.pages) >= 1
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "Agent Execution Report" in text
    assert "Prepare my daily briefing" in text
    assert "Briefing prepared from verified records." in text


def test_reports_enforce_rbac(report_env):
    client, _, admin, _, bob, run_id = report_env

    # another user cannot read alice's run report
    r = client.get(f"/reports/agent-runs/{run_id}.pdf", headers=_auth(bob))
    assert r.status_code == 403

    # unknown run
    r = client.get("/reports/agent-runs/nope.pdf", headers=_auth(bob))
    assert r.status_code == 404

    # unauthenticated
    r = client.get(f"/reports/agent-runs/{run_id}.pdf")
    assert r.status_code == 401

    # admin may read any run
    r = client.get(f"/reports/agent-runs/{run_id}.pdf", headers=_auth(admin))
    assert r.status_code == 200
