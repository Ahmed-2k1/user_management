from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException

from app.dependencies import get_db, get_email_service
from app.main import app
from app.models.user_model import UserRole
from app.services.email_service import EmailService
from app.services.user_service import UserService
from app.utils.template_manager import TemplateManager

PASSWORD = "MySuperPassword$1234"


def signup(role):
    return {"email": "new.person@example.com", "password": PASSWORD, "role": role}


async def login_headers(client, email):
    response = await client.post(
        "/login/",
        data=urlencode({"username": email, "password": PASSWORD}),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def test_register_ignores_requested_admin_role(async_client, db_session, admin_user):
    response = await async_client.post("/register/", json=signup("ADMIN"))
    assert response.status_code == 200
    assert response.json()["role"] == "ANONYMOUS"
    created = await UserService.get_by_email(db_session, "new.person@example.com")
    assert created.role == UserRole.ANONYMOUS
    assert not created.email_verified


async def test_first_registered_user_still_becomes_admin(async_client):
    response = await async_client.post("/register/", json=signup("AUTHENTICATED"))
    assert response.json()["role"] == "ADMIN"


async def test_admin_can_still_create_an_admin(async_client, admin_token):
    headers = {"Authorization": f"Bearer {admin_token}"}
    response = await async_client.post("/users/", json=signup("ADMIN"), headers=headers)
    assert response.status_code == 201
    assert response.json()["role"] == "ADMIN"


async def test_user_cannot_change_own_role(async_client, db_session, verified_user):
    headers = await login_headers(async_client, verified_user.email)
    response = await async_client.put("/users/updateMyProfile/", json={"role": "ADMIN"}, headers=headers)
    assert response.status_code == 403
    await db_session.refresh(verified_user)
    assert verified_user.role == UserRole.AUTHENTICATED


async def test_sending_back_the_current_role_is_allowed(async_client, verified_user):
    headers = await login_headers(async_client, verified_user.email)
    for body in ({"first_name": "Echo", "role": "AUTHENTICATED"}, {"role": "AUTHENTICATED"}, {"first_name": "Null", "role": None}):
        response = await async_client.put("/users/updateMyProfile/", json=body, headers=headers)
        assert response.status_code == 200, body
        assert response.json()["role"] == "AUTHENTICATED"


async def test_demoted_user_cannot_restore_role_with_old_token(async_client, db_session, verified_user):
    verified_user.role = UserRole.ADMIN
    await db_session.commit()
    headers = await login_headers(async_client, verified_user.email)
    verified_user.role = UserRole.AUTHENTICATED
    await db_session.commit()
    response = await async_client.put("/users/updateMyProfile/", json={"role": "ADMIN"}, headers=headers)
    assert response.status_code == 403


async def test_user_can_still_update_own_profile(async_client, verified_user):
    headers = await login_headers(async_client, verified_user.email)
    response = await async_client.put("/users/updateMyProfile/", json={"first_name": "Updated"}, headers=headers)
    assert response.status_code == 200
    assert response.json()["first_name"] == "Updated"


async def test_upgrade_succeeds_and_emails_once(async_client, verified_user, admin_token):
    mail = AsyncMock(spec=EmailService)
    app.dependency_overrides[get_email_service] = lambda: mail
    headers = {"Authorization": f"Bearer {admin_token}"}
    for _ in range(2):
        response = await async_client.patch(f"/users/{verified_user.id}/upgrade", headers=headers)
        assert response.status_code == 200
        assert response.json()["is_professional"] is True
    mail.send_professional_upgrade_email.assert_awaited_once_with(verified_user.email)


async def test_upgrade_reports_success_when_email_fails(async_client, verified_user, admin_token):
    mail = AsyncMock(spec=EmailService)
    mail.send_professional_upgrade_email.side_effect = OSError("mail server down")
    app.dependency_overrides[get_email_service] = lambda: mail
    headers = {"Authorization": f"Bearer {admin_token}"}
    response = await async_client.patch(f"/users/{verified_user.id}/upgrade", headers=headers)
    assert response.status_code == 200
    assert response.json()["is_professional"] is True


async def test_upgrade_email_passes_arguments_in_order():
    service = EmailService(template_manager=TemplateManager())
    service.smtp_client = MagicMock()
    await service.send_professional_upgrade_email("person@example.com")
    subject, html, recipient = service.smtp_client.send_email.call_args.args
    assert "Professional" in subject
    assert html.startswith("<p>")
    assert recipient == "person@example.com"


async def test_verification_email_has_the_new_users_id(db_session, admin_user):
    sent_ids = []
    mail = AsyncMock(spec=EmailService)
    mail.send_verification_email.side_effect = lambda user: sent_ids.append(user.id)
    user = await UserService.register_user(db_session, signup("AUTHENTICATED"), mail)
    assert sent_ids == [user.id]
    assert user.id is not None


async def test_no_account_is_saved_when_verification_email_fails(db_session, admin_user):
    mail = AsyncMock(spec=EmailService)
    mail.send_verification_email.side_effect = OSError("mail server down")
    with pytest.raises(OSError):
        await UserService.register_user(db_session, signup("AUTHENTICATED"), mail)
    await db_session.rollback()
    assert await UserService.get_by_email(db_session, "new.person@example.com") is None


async def test_database_session_keeps_the_route_status_code():
    sessions = get_db()
    await sessions.__anext__()
    with pytest.raises(HTTPException) as caught:
        await sessions.athrow(HTTPException(status_code=401, detail="no"))
    assert caught.value.status_code == 401
