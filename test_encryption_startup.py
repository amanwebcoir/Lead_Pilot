#!/usr/bin/env python
"""Verify startup and unauthenticated route protection without revealing keys."""


def main() -> int:
    from fastapi.testclient import TestClient

    from app import app

    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/api/security/encryption/status").status_code == 401
        assert client.post("/api/security/encryption/generate-key").status_code == 401
        assert client.get("/", follow_redirects=False).status_code == 303
        for path in (
            "/api/email/senders",
            "/api/outreach/campaigns",
            "/api/ai/providers",
        ):
            assert client.get(path).status_code == 401

    print("Application startup completed; protected routes require authentication.")
    print("Encryption status and key material were not exposed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
