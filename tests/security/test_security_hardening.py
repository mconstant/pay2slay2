from __future__ import annotations

from http import HTTPStatus
from pathlib import Path

from src.lib.auth import (
    hash_admin_password,
    issue_admin_session,
    session_secret,
    verify_admin_password,
)
from src.models.models import AdminUser


def test_rclone_conf_has_no_committed_credentials() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    content = (repo_root / "rclone.conf").read_text(encoding="utf-8").lower()
    assert "access_key_id" not in content
    assert "secret_access_key" not in content


def test_check_backup_does_not_enable_xtrace() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    lines = (repo_root / "scripts" / "infra" / "check_backup.sh").read_text(encoding="utf-8").splitlines()
    active_lines = [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]
    assert "set -x" not in active_lines


def test_debug_yunite_allowed_in_dry_run(client) -> None:
    resp = client.get("/debug/yunite?discord_user_id=123456")
    assert resp.status_code == HTTPStatus.OK
    assert resp.json()["config"]["dry_run"] is True


def test_debug_yunite_forbidden_in_live_mode_without_demo(client, monkeypatch) -> None:
    monkeypatch.setattr(client.app.state.config.integrations, "dry_run", False)
    monkeypatch.setenv("DEMO_MODE", "0")
    resp = client.get("/debug/yunite?discord_user_id=123456")
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_debug_yunite_requires_admin_when_live_with_demo_mode(client, monkeypatch) -> None:
    monkeypatch.setattr(client.app.state.config.integrations, "dry_run", False)
    monkeypatch.setenv("DEMO_MODE", "1")

    unauth = client.get("/debug/yunite?discord_user_id=123456")
    assert unauth.status_code == HTTPStatus.UNAUTHORIZED

    monkeypatch.setattr(
        "src.api.config.YuniteService.get_member_debug",
        lambda _self, discord_user_id: {"discord_user_id": discord_user_id, "ok": True},
    )
    admin_token = issue_admin_session("admin@example.org", session_secret())
    client.cookies.set("p2s_admin", admin_token)
    try:
        authed = client.get("/debug/yunite?discord_user_id=123456")
        assert authed.status_code == HTTPStatus.OK
        assert authed.json()["ok"] is True
    finally:
        client.cookies.delete("p2s_admin")


def test_verify_admin_password_helpers() -> None:
    hashed = hash_admin_password("s3cr3t-pass!")
    assert verify_admin_password("s3cr3t-pass!", hashed) is True
    assert verify_admin_password("wrong-pass", hashed) is False
    assert verify_admin_password("", hashed) is False
    assert verify_admin_password("s3cr3t-pass!", "") is False
    assert verify_admin_password("s3cr3t-pass!", "malformed") is False
    assert verify_admin_password("s3cr3t-pass!", "md5$1$00$00") is False
    assert verify_admin_password("s3cr3t-pass!", "pbkdf2_sha256$0$00$00") is False
    assert verify_admin_password("s3cr3t-pass!", "pbkdf2_sha256$999999999$00$00") is False


def test_admin_login_passwordless_blocked_outside_dry_run(client, db_session, monkeypatch) -> None:
    email = "nopass-live@example.org"
    if not db_session.query(AdminUser).filter(AdminUser.email == email).one_or_none():
        db_session.add(AdminUser(email=email, password_hash=None, is_active=True))
        db_session.commit()

    try:
        # Allowed in dry_run
        ok_resp = client.post("/admin/login", json={"email": email})
        assert ok_resp.status_code == HTTPStatus.OK

        # Rejected in live mode
        monkeypatch.setattr(client.app.state.config.integrations, "dry_run", False)
        blocked_resp = client.post("/admin/login", json={"email": email})
        assert blocked_resp.status_code == HTTPStatus.UNAUTHORIZED
    finally:
        client.cookies.delete("p2s_admin")
        db_session.query(AdminUser).filter(AdminUser.email == email).delete()
        db_session.commit()


def test_admin_login_enforces_password_hash(client, db_session, monkeypatch) -> None:
    email = "hashed-admin@example.org"
    password = "correct-horse-battery-staple"
    existing = db_session.query(AdminUser).filter(AdminUser.email == email).one_or_none()
    if existing:
        existing.password_hash = hash_admin_password(password)
        existing.is_active = True
    else:
        db_session.add(
            AdminUser(email=email, password_hash=hash_admin_password(password), is_active=True)
        )
    db_session.commit()

    try:
        for dry_run_mode in (True, False):
            monkeypatch.setattr(client.app.state.config.integrations, "dry_run", dry_run_mode)
            missing = client.post("/admin/login", json={"email": email})
            assert missing.status_code == HTTPStatus.UNAUTHORIZED

            wrong = client.post("/admin/login", json={"email": email, "password": "wrong"})
            assert wrong.status_code == HTTPStatus.UNAUTHORIZED

            valid = client.post("/admin/login", json={"email": email, "password": password})
            assert valid.status_code == HTTPStatus.OK
            assert valid.json()["email"] == email
    finally:
        client.cookies.delete("p2s_admin")
        db_session.query(AdminUser).filter(AdminUser.email == email).delete()
        db_session.commit()


def test_non_admin_session_cannot_access_live_debug_or_admin_login(client, monkeypatch) -> None:
    monkeypatch.setattr(client.app.state.config.integrations, "dry_run", False)
    monkeypatch.setenv("DEMO_MODE", "1")
    monkeypatch.setenv("ADMIN_DISCORD_USERNAMES", "real_admin")

    # Issue a valid regular user session cookie (not an admin cookie)
    from src.lib.auth import issue_session

    client.cookies.set("p2s_session", issue_session("999888777", session_secret()))
    try:
        assert client.get("/debug/yunite?discord_user_id=123456").status_code == HTTPStatus.UNAUTHORIZED
        assert client.post("/admin/login", json={}).status_code == HTTPStatus.UNAUTHORIZED
    finally:
        client.cookies.delete("p2s_session")
