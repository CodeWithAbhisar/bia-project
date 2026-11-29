import os
import shutil
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_TEST_TMPDIR = Path(tempfile.mkdtemp(prefix="bia_pytest_"))
_TEST_DB = _TEST_TMPDIR / "test_suite.db"

os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB.as_posix()}"
os.environ["SECRET_KEY"] = "pytest-secret-key-2026"
os.environ["GEMINI_API_KEY"] = ""
os.environ["SARVAM_API_KEY"] = ""
os.environ.pop("INTERNAL_OTP_SECRET", None)

from main import app  # noqa: E402
import models.database as db_mod  # noqa: E402
from api.auth import reset_rate_limiter  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _cleanup_test_env():
    yield
    db_mod.engine.dispose()
    shutil.rmtree(_TEST_TMPDIR, ignore_errors=True)


@pytest.fixture(autouse=True)
def _clear_rate_limits():
    reset_rate_limiter()
    yield
    reset_rate_limiter()


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def make_auth_headers(client):
    def _factory(email: str) -> dict[str, str]:
        reset_rate_limiter()
        r_otp = client.post("/api/auth/create-otp", json={"email": email})
        assert r_otp.status_code == 200, r_otp.text
        otp = r_otp.json()["otp"]
        r_ver = client.post(
            "/api/auth/verify-otp",
            json={
                "email": email,
                "otp": otp,
                "password": "StrongPass!2026",
                "full_name": "Test Owner",
                "company": "BIA Corp",
            },
        )
        assert r_ver.status_code == 200, r_ver.text
        token = r_ver.json()["access_token"]
        return {"Authorization": f"Bearer {token}"}

    return _factory
