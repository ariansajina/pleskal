import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from events.tests.factories import EventFactory

from .factories import UserFactory

User = get_user_model()


def _make_verified(user):
    """Create a verified allauth EmailAddress for the given user."""
    from allauth.account.models import EmailAddress

    EmailAddress.objects.get_or_create(
        user=user,
        email=user.email,
        defaults={"primary": True, "verified": True},
    )


@pytest.mark.django_db
class TestLoginView:
    def test_get_login_page(self):
        client = Client()
        response = client.get("/accounts/login/")
        assert response.status_code == 200

    def test_login_with_email(self):
        user = UserFactory.create(email="testuser@example.com")
        _make_verified(user)
        client = Client()
        response = client.post(
            "/accounts/login/",
            {"username": "testuser@example.com", "password": "testpass123"},
        )
        assert response.status_code == 302

    def test_login_blocked_for_unverified_email(self):
        from allauth.account.models import EmailAddress

        user = UserFactory.create(email="unverified@example.com")
        EmailAddress.objects.create(
            user=user, email=user.email, primary=True, verified=False
        )
        client = Client()
        response = client.post(
            "/accounts/login/",
            {"username": "unverified@example.com", "password": "testpass123"},
        )
        # Should not redirect to success — stays on login page (200 or re-render)
        assert response.status_code != 302 or "/accounts/login/" in response.url

    def test_login_not_blocked_by_pending_email_change(self):
        """A pending (unconfirmed) email change must not lock the user out of
        logging in with their still-verified original address — regression
        test for the login gate scoping to any unverified row on the user."""
        from allauth.account.models import EmailAddress

        user = UserFactory.create(email="old@example.com")
        _make_verified(user)
        EmailAddress.objects.create(
            user=user, email="new@example.com", primary=False, verified=False
        )
        client = Client()
        response = client.post(
            "/accounts/login/",
            {"username": "old@example.com", "password": "testpass123"},
        )
        assert response.status_code == 302
        assert "/accounts/login/" not in response.url


@pytest.mark.django_db
class TestLogoutView:
    def test_logout(self):
        user = UserFactory.create()
        client = Client()
        client.force_login(user)
        response = client.post("/accounts/logout/")
        assert response.status_code == 302


@pytest.mark.django_db
class TestPasswordResetView:
    def test_get_reset_page(self):
        client = Client()
        response = client.get("/accounts/password-reset/")
        assert response.status_code == 200

    def test_reset_always_shows_same_message(self):
        """Account enumeration hardening: always redirects."""
        client = Client()
        # Non-existent email
        response = client.post(
            "/accounts/password-reset/",
            {"email": "nonexistent@example.com"},
        )
        assert response.status_code == 302

        # Existing email
        UserFactory.create(email="exists@example.com")
        response = client.post(
            "/accounts/password-reset/",
            {"email": "exists@example.com"},
        )
        assert response.status_code == 302


@pytest.mark.django_db
class TestAccountProfileView:
    def test_redirects_to_publisher_profile(self):
        user = UserFactory.create(display_name="Test User")
        client = Client()
        client.force_login(user)
        response = client.get("/accounts/profile/")
        assert response.status_code == 302
        assert user.display_name_slug in response.url

    def test_requires_login(self):
        client = Client()
        response = client.get("/accounts/profile/")
        assert response.status_code == 302
        assert "/accounts/login/" in response.url


@pytest.mark.django_db
class TestPublisherListView:
    def test_lists_named_publishers_with_upcoming_counts(self, client):
        studio = UserFactory.create(display_name="Studio X")
        EventFactory.create_batch(2, submitted_by=studio)
        source = UserFactory.create(
            display_name="Dansehallerne", is_system_account=True
        )
        response = client.get("/accounts/publishers/")
        assert response.status_code == 200
        counts = {
            p.public_name: p.upcoming_count for p in response.context["publishers"]
        }
        assert counts == {"Dansehallerne": 0, "Studio X": 2}
        html = response.content.decode()
        assert f"/accounts/publishers/{studio.display_name_slug}/" in html
        assert f"/accounts/publishers/{source.display_name_slug}/" in html

    def test_excludes_unlisted_accounts(self, client):
        EventFactory.create(submitted_by=UserFactory.create(display_name=""))
        UserFactory.create(display_name="No Events Yet")
        EventFactory.create(
            submitted_by=UserFactory.create(display_name="Only Drafts"), is_draft=True
        )
        EventFactory.create(
            submitted_by=UserFactory.create(display_name="Gone", is_active=False)
        )
        response = client.get("/accounts/publishers/")
        assert list(response.context["publishers"]) == []

    def test_ordered_case_insensitively(self, client):
        for name in ["beta", "Alpha", "Gamma"]:
            UserFactory.create(display_name=name, is_system_account=True)
        response = client.get("/accounts/publishers/")
        names = [p.public_name for p in response.context["publishers"]]
        assert names == ["Alpha", "beta", "Gamma"]


@pytest.mark.django_db
class TestPublisherProfileView:
    def test_show_upcoming_events(self):
        user = UserFactory.create(display_name="Profile User")
        client = Client()
        response = client.get(f"/accounts/publishers/{user.display_name_slug}/")
        assert response.status_code == 200

    def test_show_past_events(self):
        user = UserFactory.create(display_name="Past Events User")
        client = Client()
        response = client.get(f"/accounts/publishers/{user.display_name_slug}/?past=1")
        assert response.status_code == 200
        assert response.context["show_past"] is True

    def test_events_are_paginated_without_descriptions(self):
        from accounts.views import PUBLISHER_EVENTS_PER_PAGE

        user = UserFactory.create(display_name="Busy Venue")
        EventFactory.create_batch(PUBLISHER_EVENTS_PER_PAGE + 2, submitted_by=user)
        client = Client()
        url = f"/accounts/publishers/{user.display_name_slug}/"
        first = client.get(url)
        assert len(first.context["events"]) == PUBLISHER_EVENTS_PER_PAGE
        assert first.context["page_obj"].paginator.num_pages == 2
        assert b"page=2" in first.content
        assert "description" in first.context["events"][0].get_deferred_fields()
        second = client.get(url + "?past=0&page=2")
        assert len(second.context["events"]) == 2

    def test_404_for_unknown_publisher(self):
        client = Client()
        response = client.get("/accounts/publishers/no-such-user/")
        assert response.status_code == 404

    def test_draft_badge_shown_to_owner(self):
        user = UserFactory.create(display_name="Draft Owner")
        EventFactory.create(submitted_by=user, is_draft=True, title="Secret Draft")
        client = Client()
        client.force_login(user)
        response = client.get(f"/accounts/publishers/{user.display_name_slug}/")
        assert b"Secret Draft" in response.content
        assert b'class="badge badge--draft"' in response.content

    def test_draft_badge_never_shown_to_public(self):
        user = UserFactory.create(display_name="Draft Owner Two")
        EventFactory.create(submitted_by=user, is_draft=True, title="Hidden Draft")
        client = Client()
        response = client.get(f"/accounts/publishers/{user.display_name_slug}/")
        assert b"Hidden Draft" not in response.content
        assert b'class="badge badge--draft"' not in response.content


@pytest.mark.django_db
class TestEditProfileView:
    def test_get_edit_profile(self):
        user = UserFactory.create()
        client = Client()
        client.force_login(user)
        response = client.get("/accounts/profile/edit/")
        assert response.status_code == 200

    def test_post_valid_updates_profile(self):
        user = UserFactory.create()
        client = Client()
        client.force_login(user)
        response = client.post(
            "/accounts/profile/edit/",
            {"display_name": "New Name"},
        )
        assert response.status_code == 302
        user.refresh_from_db()
        assert user.display_name == "New Name"

    def test_post_invalid_rerenders_form(self):
        UserFactory.create(email="taken@example.com")
        user = UserFactory.create()
        client = Client()
        client.force_login(user)
        response = client.post(
            "/accounts/profile/edit/",
            {"email": "taken@example.com"},
        )
        assert response.status_code == 200

    def test_email_change_requires_confirmation(self):
        """Changing email creates an unverified EmailAddress and sends a
        confirmation link, but doesn't touch User.email until confirmed."""
        from allauth.account.models import EmailAddress

        user = UserFactory.create(email="old@example.com")
        client = Client()
        client.force_login(user)
        response = client.post(
            "/accounts/profile/edit/",
            {
                "display_name": user.display_name,
                "email": "new@example.com",
                "current_password": "testpass123",
            },
        )
        assert response.status_code == 302
        user.refresh_from_db()
        assert user.email == "old@example.com"
        pending = EmailAddress.objects.get(user=user, email="new@example.com")
        assert not pending.verified
        assert not pending.primary

    def test_email_unchanged_does_not_create_pending_address(self):
        from allauth.account.models import EmailAddress

        user = UserFactory.create(email="same@example.com")
        client = Client()
        client.force_login(user)
        client.post(
            "/accounts/profile/edit/",
            {"display_name": user.display_name, "email": "same@example.com"},
        )
        assert not EmailAddress.objects.filter(user=user).exists()

    def test_repeated_email_change_does_not_accumulate_pending_rows(self):
        """A second change request (typo fix, resend, changed their mind)
        replaces the earlier pending address instead of piling up rows."""
        from allauth.account.models import EmailAddress

        user = UserFactory.create(email="old@example.com")
        client = Client()
        client.force_login(user)
        client.post(
            "/accounts/profile/edit/",
            {
                "display_name": user.display_name,
                "email": "typo@example.com",
                "current_password": "testpass123",
            },
        )
        client.post(
            "/accounts/profile/edit/",
            {
                "display_name": user.display_name,
                "email": "fixed@example.com",
                "current_password": "testpass123",
            },
        )
        pending = EmailAddress.objects.filter(user=user, verified=False, primary=False)
        assert pending.count() == 1
        assert pending.get().email == "fixed@example.com"

    def test_email_change_with_wrong_password_is_rejected(self):
        from allauth.account.models import EmailAddress

        user = UserFactory.create(email="old@example.com", display_name="Old Name")
        client = Client()
        client.force_login(user)
        response = client.post(
            "/accounts/profile/edit/",
            {
                "display_name": "New Name",
                "email": "attacker@example.com",
                "current_password": "wrongpassword",
            },
        )
        assert response.status_code == 200
        assert b"Enter your current password" in response.content
        assert not EmailAddress.objects.filter(email="attacker@example.com").exists()
        user.refresh_from_db()
        assert user.display_name == "Old Name"

    def test_email_change_without_password_is_rejected(self):
        from allauth.account.models import EmailAddress

        user = UserFactory.create(email="old@example.com")
        client = Client()
        client.force_login(user)
        response = client.post(
            "/accounts/profile/edit/",
            {"display_name": user.display_name, "email": "new@example.com"},
        )
        assert response.status_code == 200
        assert not EmailAddress.objects.filter(email="new@example.com").exists()

    def test_other_changes_do_not_need_password(self):
        user = UserFactory.create(email="same@example.com")
        client = Client()
        client.force_login(user)
        response = client.post(
            "/accounts/profile/edit/",
            {"display_name": "Renamed", "email": "same@example.com"},
        )
        assert response.status_code == 302
        user.refresh_from_db()
        assert user.display_name == "Renamed"


@pytest.mark.django_db
class TestChangePasswordView:
    def test_get_change_password_page(self):
        user = UserFactory.create()
        client = Client()
        client.force_login(user)
        response = client.get("/accounts/change-password/")
        assert response.status_code == 200

    def test_post_valid_changes_password(self):
        user = UserFactory.create()
        client = Client()
        client.force_login(user)
        response = client.post(
            "/accounts/change-password/",
            {
                "old_password": "testpass123",
                "new_password1": "CorrectHorse99!",
                "new_password2": "CorrectHorse99!",
            },
        )
        assert response.status_code == 302

    def test_post_wrong_old_password_rerenders(self):
        user = UserFactory.create()
        client = Client()
        client.force_login(user)
        response = client.post(
            "/accounts/change-password/",
            {
                "old_password": "wrongpassword",
                "new_password1": "CorrectHorse99!",
                "new_password2": "CorrectHorse99!",
            },
        )
        assert response.status_code == 200


@pytest.mark.django_db
class TestAccountDeleteView:
    def test_delete_requires_login(self):
        client = Client()
        response = client.get("/accounts/delete/")
        assert response.status_code == 302
        assert "/accounts/login/" in response.url

    def test_get_delete_confirmation(self):
        user = UserFactory.create()
        client = Client()
        client.force_login(user)
        response = client.get("/accounts/delete/")
        assert response.status_code == 200

    def test_delete_account(self):
        user = UserFactory.create()
        client = Client()
        client.force_login(user)
        response = client.post("/accounts/delete/", {"password": "testpass123"})
        assert response.status_code == 302
        assert not User.objects.filter(pk=user.pk).exists()

    def test_delete_anonymizes_events(self):
        user = UserFactory.create()
        event = EventFactory.create(submitted_by=user)
        client = Client()
        client.force_login(user)
        client.post("/accounts/delete/", {"password": "testpass123"})
        event.refresh_from_db()
        assert event.submitted_by is None

    def test_delete_keeping_events_still_removes_drafts(self):
        from events.models import Event

        user = UserFactory.create()
        published = EventFactory.create(submitted_by=user)
        EventFactory.create(submitted_by=user, is_draft=True)
        other_draft = EventFactory.create(is_draft=True)
        client = Client()
        client.force_login(user)
        client.post("/accounts/delete/", {"password": "testpass123"})
        assert set(Event.objects.values_list("pk", flat=True)) == {
            published.pk,
            other_draft.pk,
        }

    def test_delete_with_delete_posts_removes_events(self):
        from events.models import Event

        user = UserFactory.create()
        event = EventFactory.create(submitted_by=user)
        client = Client()
        client.force_login(user)
        client.post(
            "/accounts/delete/", {"password": "testpass123", "delete_posts": "1"}
        )
        assert not Event.objects.filter(pk=event.pk).exists()

    def test_wrong_password_keeps_account(self):
        user = UserFactory.create()
        event = EventFactory.create(submitted_by=user)
        client = Client()
        client.force_login(user)
        response = client.post(
            "/accounts/delete/", {"password": "wrongpassword", "delete_posts": "1"}
        )
        assert response.status_code == 200
        assert b"Incorrect password." in response.content
        assert User.objects.filter(pk=user.pk).exists()
        event.refresh_from_db()
        assert event.submitted_by == user

    def test_missing_password_keeps_account(self):
        user = UserFactory.create()
        client = Client()
        client.force_login(user)
        response = client.post("/accounts/delete/")
        assert response.status_code == 200
        assert User.objects.filter(pk=user.pk).exists()

    def test_delete_logs_out_user(self):
        user = UserFactory.create()
        client = Client()
        client.force_login(user)
        client.post("/accounts/delete/", {"password": "testpass123"})
        response = client.get("/accounts/delete/")
        assert response.status_code == 302
        assert "/accounts/login/" in response.url
