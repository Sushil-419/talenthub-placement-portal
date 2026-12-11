import os
import tempfile
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi.testclient import TestClient

# Use an isolated temporary database for automated tests
_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()

import app.core.database as db_module
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

_test_engine = create_async_engine(f"sqlite+aiosqlite:///{_tmp_db.name}", echo=False)
db_module.engine = _test_engine
db_module.AsyncSessionLocal = sessionmaker(_test_engine, class_=AsyncSession, expire_on_commit=False)

import main as main_module

main_module.AsyncSessionLocal = db_module.AsyncSessionLocal
from main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c
    try:
        os.unlink(_tmp_db.name)
    except OSError:
        pass


def _login(client: TestClient, email: str, password: str = "password123") -> dict:
    res = client.post("/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return res.json()


# ---- C1: Security Verification Tests ----


def test_forged_jwt_with_old_hardcoded_secret_rejected(client: TestClient):
    forged = jwt.encode(
        {
            "sub": "999",
            "role": "COORDINATOR",
            "linked_id": None,
            "exp": datetime.now(timezone.utc) + timedelta(hours=1),
        },
        "talenthub-dev-secret-key-change-in-production",
        algorithm="HS256",
    )
    res = client.get("/coordinator/stats", headers={"Authorization": f"Bearer {forged}"})
    assert res.status_code == 401


def test_company_cannot_dump_all_students(client: TestClient):
    hr = _login(client, "hr@abctech.com")
    res = client.get("/students", headers={"Authorization": f"Bearer {hr['access_token']}"})
    assert res.status_code == 403


def test_student_cannot_create_job_or_access_coordinator_stats(client: TestClient):
    student = _login(client, "rahul@student.talenthub.edu")
    headers = {"Authorization": f"Bearer {student['access_token']}"}
    r_job = client.post("/jobs", json={"role_title": "Fake Role", "package_lpa": 50}, headers=headers)
    assert r_job.status_code == 403
    r_stats = client.get("/coordinator/stats", headers=headers)
    assert r_stats.status_code == 403


def test_cors_blocks_untrusted_origin(client: TestClient):
    res = client.options(
        "/auth/login",
        headers={
            "Origin": "https://evil.example.com",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert res.headers.get("access-control-allow-origin") != "https://evil.example.com"


def test_cors_allows_local_frontend_origin(client: TestClient):
    res = client.options(
        "/auth/login",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert res.headers.get("access-control-allow-origin") == "http://localhost:5173"


def test_security_headers_present(client: TestClient):
    res = client.get("/")
    assert res.status_code == 200
    assert res.headers.get("x-content-type-options") == "nosniff"
    assert res.headers.get("x-frame-options") == "DENY"


def test_cross_company_idor_blocked(client: TestClient):
    rahul = _login(client, "rahul@student.talenthub.edu")
    # Job 1 belongs to ABC Technologies
    r_app = client.post("/applications", json={"job_id": 1}, headers={"Authorization": f"Bearer {rahul['access_token']}"})
    assert r_app.status_code == 200
    app_id = r_app.json()["id"]

    # XYZ Corp tries to shortlist/view ABC's applicant
    xyz = _login(client, "hr@xyzcorp.com")
    xyz_headers = {"Authorization": f"Bearer {xyz['access_token']}"}
    assert client.get("/applications/job/1", headers=xyz_headers).status_code == 403
    assert client.patch(f"/applications/{app_id}/status", json={"status": "SHORTLISTED"}, headers=xyz_headers).status_code == 403


def test_workflow_bypass_offer_without_interview_blocked(client: TestClient):
    priya = _login(client, "priya@student.talenthub.edu")
    r_app = client.post("/applications", json={"job_id": 2}, headers={"Authorization": f"Bearer {priya['access_token']}"})
    assert r_app.status_code == 200
    app_id = r_app.json()["id"]

    abc = _login(client, "hr@abctech.com")
    abc_headers = {"Authorization": f"Bearer {abc['access_token']}"}
    # Attempt to issue offer directly on APPLIED application
    r_offer = client.post("/offers", json={"application_id": app_id, "package_lpa": 9.0}, headers=abc_headers)
    assert r_offer.status_code == 400


# ---- C3: End-to-End Regression Tests ----


def test_full_authorized_placement_workflow_regression(client: TestClient):
    rahul = _login(client, "rahul@student.talenthub.edu")
    abc = _login(client, "hr@abctech.com")
    coord = _login(client, "coordinator@talenthub.edu")

    rahul_h = {"Authorization": f"Bearer {rahul['access_token']}"}
    abc_h = {"Authorization": f"Bearer {abc['access_token']}"}
    coord_h = {"Authorization": f"Bearer {coord['access_token']}"}

    # 1. Student profile & eligible jobs
    me = client.get("/students/me", headers=rahul_h)
    assert me.status_code == 200
    jobs = client.get("/jobs", headers=rahul_h)
    assert jobs.status_code == 200 and len(jobs.json()) >= 3

    # 2. Rahul applies to Job 2 (QA Engineer by ABC)
    apply_res = client.post("/applications", json={"job_id": 2}, headers=rahul_h)
    assert apply_res.status_code == 200
    app_id = apply_res.json()["id"]

    # 3. Company shortlists -> schedules interview -> records PASS -> issues offer
    assert client.patch(f"/applications/{app_id}/status", json={"status": "SHORTLISTED"}, headers=abc_h).status_code == 200
    sched = client.post(
        "/interviews/schedule",
        json={"application_id": app_id, "scheduled_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), "notes": "Tech round"},
        headers=abc_h,
    )
    assert sched.status_code == 200
    assert sched.json()["status"] == "INTERVIEW_SCHEDULED"

    res_int = client.patch(f"/interviews/{app_id}/result", json={"result": "PASS", "notes": "Strong"}, headers=abc_h)
    assert res_int.status_code == 200

    offer_res = client.post("/offers", json={"application_id": app_id, "package_lpa": 6.5}, headers=abc_h)
    assert offer_res.status_code == 200
    assert offer_res.json()["status"] == "OFFERED"

    # 4. Student accepts offer; duplicate offer response blocked
    accept_res = client.patch(f"/offers/{app_id}/respond", json={"accept": True}, headers=rahul_h)
    assert accept_res.status_code == 200
    assert accept_res.json()["status"] == "ACCEPTED"

    replay_res = client.patch(f"/offers/{app_id}/respond", json={"accept": False}, headers=rahul_h)
    assert replay_res.status_code == 400

    # 5. Coordinator views stats and all students/applications
    assert client.get("/students", headers=coord_h).status_code == 200
    stats = client.get("/coordinator/stats", headers=coord_h)
    assert stats.status_code == 200
    assert stats.json()["total_accepted"] >= 1
