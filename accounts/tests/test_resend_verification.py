from datetime import timedelta
from unittest import mock

import pytest
from allauth.account.models import EmailAddress
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from accounts.models import ClaimCode, User

from .factories import UserFactory

pytestmark = pytest.mark.django_db
PASSWORD = "correct-horse-battery-77"  # noqa: S105
SEND = "allauth.account.models.EmailAddress.send_confirmation"


def _unverified(email="new@example.com", **kwargs):
    user = UserFactory.create(email=email, **kwargs)
    EmailAddress.objects.create(user=user, email=email, primary=True, verified=False)
    mail.outbox.clear()
    return user


def _resend(client, email="new@example.com", **extra):
    return client.post(reverse("resend_verification"), {"email": email}, **extra)


def test_failed_email_at_signup_is_recoverable(client):
    ClaimCode.objects.create(
        code="ABCDEFGH", expires_at=timezone.now() + timedelta(days=5)
    )
    client.post(reverse("claim"), {"code": "ABCDEFGH"})
    with mock.patch(SEND, side_effect=OSError("provider down")):
        response = client.post(
            reverse("claim_register"),
            {
                "email": "new@example.com",
                "display_name": "New",
                "password1": PASSWORD,
                "password2": PASSWORD,
            },
        )
    assert response.status_code == 302
    assert response.url == reverse("resend_verification")
    assert User.objects.filter(email="new@example.com").exists()

    mail.outbox.clear()
    _resend(client)
    assert [m.to for m in mail.outbox] == [["new@example.com"]]


def test_same_answer_for_unknown_verified_and_unverified(client):
    _unverified()
    verified = UserFactory.create(email="done@example.com")
    EmailAddress.objects.create(
        user=verified, email=verified.email, primary=True, verified=True
    )
    mail.outbox.clear()
    pages = {
        client.post(
            reverse("resend_verification"), {"email": email}, follow=True
        ).content
        for email in ("NEW@example.com", "done@example.com", "nobody@example.com")
    }
    assert len({b"waiting to be verified" in page for page in pages}) == 1
    assert [m.to for m in mail.outbox] == [["new@example.com"]]


def test_inactive_account_gets_no_email(client):
    _unverified(is_active=False)
    _resend(client)
    assert mail.outbox == []


def test_emails_per_address_are_capped_across_ips(client):
    _unverified()
    for i in range(5):
        assert _resend(client, HTTP_X_REAL_IP=f"10.0.0.{i}").status_code == 302
    assert len(mail.outbox) == 3


def test_rate_limited_per_ip(client):
    statuses = [_resend(client).status_code for _ in range(6)]
    assert statuses == [302] * 5 + [429]


def test_provider_failure_is_not_an_error_page(client):
    _unverified()
    with mock.patch(SEND, side_effect=OSError("provider down")):
        assert _resend(client).status_code == 302


def test_page_is_linked_from_login(client):
    assert client.get(reverse("resend_verification")).status_code == 200
    assert (
        reverse("resend_verification") in client.get(reverse("login")).content.decode()
    )
