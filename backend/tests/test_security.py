"""Regression tests for access control, secret handling and upload safety."""
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import sessionmaker

import app.main
from app.core.config import Settings
from app.models.agent import Agent
from app.models.system_settings import SystemSettings
from app.models.user import User
from app.services.auth_service import create_access_token, hash_password

BACKEND_DIR = Path(__file__).parent.parent
UPLOADS_DIR = BACKEND_DIR / "data" / "uploads"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
HTML = b"<html><script>alert(1)</script></html>"


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def other_user(db_session):
    user = User(username="other", email="other@example.com", hashed_password=hash_password("password123"))
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture
def upload_file():
    """Create a file under the uploads directory and remove it afterwards."""
    created = []

    def _create(relative_path, content):
        path = UPLOADS_DIR / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        created.append(path)
        return path

    yield _create
    for path in created:
        path.unlink(missing_ok=True)


# ── JWT secret ────────────────────────────────────────────────────────────────

def test_settings_reject_missing_jwt_secret(monkeypatch):
    monkeypatch.delenv("JWT_SECRET", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, gemini_api_key="k")


@pytest.mark.parametrize("secret", ["", "short", "change-me-in-production-use-random-32-chars"])
def test_settings_reject_weak_jwt_secret(secret):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, gemini_api_key="k", jwt_secret=secret)


def test_settings_error_does_not_print_secrets(monkeypatch):
    monkeypatch.delenv("JWT_SECRET", raising=False)
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None, gemini_api_key="super-private-key")
    assert "super-private-key" not in str(exc.value)


# ── Suspension ────────────────────────────────────────────────────────────────

def test_suspended_user_cannot_log_in(client, db_session, test_user):
    test_user.is_suspended = True
    db_session.commit()
    resp = client.post("/auth/login", json={"email": test_user.email, "password": "password123"})
    assert resp.status_code == 403


def test_suspension_is_not_revealed_without_the_password(client, db_session, test_user):
    test_user.is_suspended = True
    db_session.commit()
    resp = client.post("/auth/login", json={"email": test_user.email, "password": "wrong-password"})
    assert resp.status_code == 401


def test_suspension_revokes_existing_access_token(client, db_session, test_user, user_token):
    test_user.is_suspended = True
    db_session.commit()
    assert client.get("/auth/me", headers=bearer(user_token)).status_code == 401


def test_suspended_user_cannot_refresh(client, db_session, test_user):
    tokens = client.post("/auth/login", json={"email": test_user.email, "password": "password123"}).json()
    test_user.is_suspended = True
    db_session.commit()
    assert client.post("/auth/refresh", headers=bearer(tokens["refresh_token"])).status_code == 401


# ── Agents ────────────────────────────────────────────────────────────────────

@pytest.fixture
def private_agent(db_session, other_user):
    agent = Agent(name="Private", description="d", instruction_template="secret prompt",
                  user_id=other_user.id, is_public=False)
    db_session.add(agent)
    db_session.commit()
    return agent


def test_get_agent_requires_login(client, private_agent):
    assert client.get(f"/agents/{private_agent.id}").status_code == 401


def test_get_agent_hides_other_users_private_agent(client, private_agent, user_token):
    assert client.get(f"/agents/{private_agent.id}", headers=bearer(user_token)).status_code == 404


def test_get_agent_allows_public_agent(client, db_session, private_agent, user_token):
    private_agent.is_public = True
    db_session.commit()
    assert client.get(f"/agents/{private_agent.id}", headers=bearer(user_token)).status_code == 200


# ── Serving uploads ───────────────────────────────────────────────────────────

def test_documents_are_not_publicly_served(client, upload_file):
    upload_file("documents/test_private.pdf", b"%PDF-1.4 private")
    assert client.get("/uploads/documents/test_private.pdf").status_code == 404
    assert client.get("/uploads/documents%2Ftest_private.pdf").status_code == 404


def test_previously_uploaded_html_is_not_served(client, upload_file):
    upload_file("test_evil.html", HTML)
    assert client.get("/uploads/test_evil.html").status_code == 404


def test_images_are_served_with_nosniff(client, upload_file):
    upload_file("test_ok.png", PNG)
    resp = client.get("/uploads/test_ok.png")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.headers["x-content-type-options"] == "nosniff"


# ── Accepting uploads ─────────────────────────────────────────────────────────

def test_avatar_rejects_non_image_content(client, user_token):
    resp = client.post("/auth/avatar", files={"file": ("a.png", HTML, "image/png")}, headers=bearer(user_token))
    assert resp.status_code == 415


def test_avatar_extension_comes_from_content(client, user_token):
    resp = client.post("/auth/avatar", files={"file": ("evil.html", PNG, "image/png")}, headers=bearer(user_token))
    assert resp.status_code == 200
    url = resp.json()["avatar_url"]
    (UPLOADS_DIR / Path(url).name).unlink(missing_ok=True)
    assert url.endswith(".png")


@pytest.fixture
def conversation_id(client, user_token):
    agent = client.post("/agents", json={"name": "Img", "instruction_template": "x"}, headers=bearer(user_token)).json()
    return client.post("/conversations", json={"agent_id": agent["id"]}, headers=bearer(user_token)).json()["id"]


def test_chat_image_rejects_non_image_content(client, user_token, conversation_id):
    before = set(UPLOADS_DIR.iterdir())
    with patch("app.services.chat_service.get_gemini_vision_response", return_value=("hi", {})):
        resp = client.post(f"/conversations/{conversation_id}/messages/image",
                           files={"image": ("a.html", HTML, "image/png")}, headers=bearer(user_token))
    for leftover in set(UPLOADS_DIR.iterdir()) - before:
        leftover.unlink()
    assert resp.status_code == 415


def test_chat_image_uses_detected_type(client, user_token, conversation_id):
    with patch("app.services.chat_service.get_gemini_vision_response", return_value=("hi", {})) as gemini:
        resp = client.post(f"/conversations/{conversation_id}/messages/image",
                           files={"image": ("a.html", PNG, "image/jpeg")}, headers=bearer(user_token))
    assert resp.status_code == 201
    url = resp.json()["user_message"]["image_url"]
    (UPLOADS_DIR / Path(url).name).unlink(missing_ok=True)
    assert url.endswith(".png")
    assert gemini.call_args.kwargs["mime_type"] == "image/png"


def _upload_pdf(client, token, content, name="test_sec.pdf"):
    with patch("app.api.v1.documents.process_document_background"):
        return client.post("/documents/upload", files={"file": (name, content, "application/pdf")},
                           headers=bearer(token))


def test_document_rejects_non_pdf_content(client, user_token):
    resp = _upload_pdf(client, user_token, HTML)
    if resp.status_code == 200:
        client.delete(f"/documents/{resp.json()['id']}", headers=bearer(user_token))
    assert resp.status_code == 400


def test_document_rejects_oversized_file(client, user_token):
    resp = _upload_pdf(client, user_token, b"%PDF-1.4" + b"0" * (5 * 1024 * 1024))
    if resp.status_code == 200:
        client.delete(f"/documents/{resp.json()['id']}", headers=bearer(user_token))
    assert resp.status_code == 413


def test_document_response_hides_server_path(client, user_token):
    resp = _upload_pdf(client, user_token, b"%PDF-1.4 ok")
    client.delete(f"/documents/{resp.json()['id']}", headers=bearer(user_token))
    assert resp.status_code == 200
    assert "file_path" not in resp.json()


# ── Maintenance mode ──────────────────────────────────────────────────────────

@pytest.fixture
def maintenance(client, db_session, monkeypatch):
    # The middleware opens its own session, so point it at the test database.
    monkeypatch.setattr(app.main, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    db_session.query(SystemSettings).first().maintenance_mode = True
    db_session.commit()


def test_admin_can_sign_in_during_maintenance(client, test_admin, maintenance):
    login = client.post("/auth/login", json={"email": test_admin.email, "password": "adminpass123"})
    assert login.status_code == 200
    tokens = login.json()
    assert client.get("/auth/me", headers=bearer(tokens["access_token"])).status_code == 200
    assert client.post("/auth/refresh", headers=bearer(tokens["refresh_token"])).status_code == 200


def test_maintenance_still_blocks_other_routes(client, test_user, maintenance):
    token = create_access_token(test_user.id)
    assert client.get("/conversations", headers=bearer(token)).status_code == 503


# ── Repository hygiene ────────────────────────────────────────────────────────

def test_no_secrets_or_user_data_are_tracked():
    tracked = subprocess.run(
        ["git", "ls-files", ".env", "data", "app/data"],
        cwd=BACKEND_DIR, capture_output=True, text=True,
    )
    if tracked.returncode != 0:
        pytest.skip("not a git checkout")
    assert [f for f in tracked.stdout.split() if not f.endswith(".gitkeep")] == []
