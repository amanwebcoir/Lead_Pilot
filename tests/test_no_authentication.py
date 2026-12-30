import os
import subprocess
import sys

from fastapi.testclient import TestClient

from app import app


def test_pages_and_apis_are_available_without_login_or_csrf():
    client = TestClient(app, base_url="http://127.0.0.1")

    dashboard = client.get("/")
    campaigns = client.get("/api/email/campaigns")
    encryption_endpoint = client.post("/api/security/encryption/generate-key")

    assert dashboard.status_code == 200
    assert "Log out" not in dashboard.text
    assert 'name="csrf-token"' not in dashboard.text
    assert campaigns.status_code == 200
    assert encryption_endpoint.status_code == 410
    assert not any("leadpilot_session" in value for value in client.cookies.keys())


def test_login_routes_and_authentication_middleware_are_absent():
    paths = {getattr(route, "path", "") for route in app.routes}
    middleware_names = {middleware.cls.__name__ for middleware in app.user_middleware}

    assert "/login" not in paths
    assert "/logout" not in paths
    assert "AuthMiddleware" not in middleware_names
    assert "SessionMiddleware" not in middleware_names


def test_app_import_does_not_require_session_secret_or_testing_bypass():
    environment = os.environ.copy()
    environment.pop("LEADPILOT_SESSION_SECRET", None)
    environment.pop("LEADPILOT_TESTING_AUTH_BYPASS", None)

    completed = subprocess.run(
        [sys.executable, "-c", "import app"],
        cwd=os.path.dirname(os.path.dirname(__file__)),
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
