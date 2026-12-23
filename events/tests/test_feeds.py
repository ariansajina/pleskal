"""Tests for iCal and RSS feeds."""

from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from accounts.tests.factories import UserFactory
from events.feeds import _render_ical_feed
from events.models import Event, EventCategory, FeedHit
from events.tests.factories import EventFactory


def _past_event(days_ago=5, **kwargs):
    """Create an event with a past start_datetime (bypassing model clean)."""
    e = Event(
        title=kwargs.get("title", "Past Event"),
        start_datetime=timezone.now() - timezone.timedelta(days=days_ago),
        venue_name=kwargs.get("venue_name", "Old Hall"),
        category=kwargs.get("category", "social"),
    )
    e.save()
    return e


@pytest.mark.django_db
class TestRSSFeed:
    def test_rss_returns_200(self, client):
        resp = client.get(reverse("event_rss_feed"))
        assert resp.status_code == 200

    def test_rss_content_type(self, client):
        resp = client.get(reverse("event_rss_feed"))
        assert "xml" in resp["Content-Type"]

    def test_rss_contains_upcoming_event(self, client):
        event = EventFactory.create()
        resp = client.get(reverse("event_rss_feed"))
        assert str(event.title).encode() in resp.content

    def test_rss_excludes_past_events(self, client):
        _past_event(title="Gone Event")
        resp = client.get(reverse("event_rss_feed"))
        assert b"Gone Event" not in resp.content

    def test_rss_category_filter(self, client):
        workshop = EventFactory.create(category="workshop")
        social = EventFactory.create(category="social")
        resp = client.get(reverse("event_rss_feed") + "?category=workshop")
        assert str(workshop.title).encode() in resp.content
        assert str(social.title).encode() not in resp.content

    def test_rss_no_submitter_identity(self, client):
        user = UserFactory.create(email="private@example.com")
        EventFactory.create(submitted_by=user)
        resp = client.get(reverse("event_rss_feed"))
        assert b"private@example.com" not in resp.content

    def test_rss_is_valid_xml(self, client):
        EventFactory.create()
        resp = client.get(reverse("event_rss_feed"))
        import xml.etree.ElementTree as ET

        # Should not raise
        ET.fromstring(resp.content)

    def test_rss_records_hit(self, client):
        client.get(reverse("event_rss_feed"))
        assert FeedHit.objects.filter(feed_type=FeedHit.RSS).exists()

    def test_rss_hit_count_increments(self, client):
        client.get(reverse("event_rss_feed"))
        client.get(reverse("event_rss_feed"))
        total = sum(h.count for h in FeedHit.objects.filter(feed_type=FeedHit.RSS))
        assert total >= 2


@pytest.mark.django_db
class TestICalFeed:
    def test_ical_returns_200(self, client):
        resp = client.get(reverse("event_ical_feed"))
        assert resp.status_code == 200

    def test_ical_content_type(self, client):
        resp = client.get(reverse("event_ical_feed"))
        assert "calendar" in resp["Content-Type"]

    def test_ical_begins_with_vcalendar(self, client):
        resp = client.get(reverse("event_ical_feed"))
        assert resp.content.startswith(b"BEGIN:VCALENDAR")

    def test_ical_contains_upcoming_event(self, client):
        event = EventFactory.create()
        resp = client.get(reverse("event_ical_feed"))
        assert str(event.title).encode() in resp.content

    def test_ical_excludes_events_older_than_retention_window(self, client):
        _past_event(days_ago=31, title="Past iCal Event")
        resp = client.get(reverse("event_ical_feed"))
        assert b"Past iCal Event" not in resp.content

    def test_ical_keeps_recently_ended_events(self, client):
        _past_event(days_ago=29, title="Recent iCal Event")
        resp = client.get(reverse("event_ical_feed"))
        assert b"Recent iCal Event" in resp.content

    def test_ical_window_counts_from_end_of_long_event(self, client):
        e = _past_event(days_ago=60, title="Long Run")
        e.end_datetime = timezone.now() - timezone.timedelta(days=10)
        e.save()
        resp = client.get(reverse("event_ical_feed"))
        assert b"Long Run" in resp.content

    def test_ical_category_filter(self, client):
        workshop = EventFactory.create(category="workshop")
        social = EventFactory.create(category="social")
        resp = client.get(reverse("event_ical_feed") + "?category=workshop")
        assert str(workshop.title).encode() in resp.content
        assert str(social.title).encode() not in resp.content

    def test_ical_no_submitter_identity(self, client):
        user = UserFactory.create(email="secret@example.com")
        EventFactory.create(submitted_by=user)
        resp = client.get(reverse("event_ical_feed"))
        assert b"secret@example.com" not in resp.content

    def test_ical_contains_venue(self, client):
        EventFactory.create(
            venue_name="The Grand Hall",
            venue_address="1 Dance St",
        )
        resp = client.get(reverse("event_ical_feed"))
        assert b"The Grand Hall" in resp.content

    def test_ical_contains_uid(self, client):
        event = EventFactory.create()
        resp = client.get(reverse("event_ical_feed"))
        assert str(event.id).encode() in resp.content

    def test_ical_uid_stable_across_delete_recreate_for_scraped_event(self, client):
        """A scraped event's iCal UID must survive delete+recreate by the
        importer (same external_source/source_url/start_datetime), so
        subscriber calendars don't see a duplicate entry."""
        from events.feeds import stable_uid

        original = EventFactory.create(
            external_source="hautscene",
            source_url="https://hautscene.dk/event/1",
        )
        uid_before = stable_uid(original)
        original_id = original.pk
        original.delete()

        recreated = EventFactory.create(
            external_source="hautscene",
            source_url="https://hautscene.dk/event/1",
            start_datetime=original.start_datetime,
        )
        assert recreated.pk != original_id
        assert stable_uid(recreated) == uid_before

    def test_ical_uid_differs_for_different_scraped_events(self, client):
        from events.feeds import stable_uid

        e1 = EventFactory.create(
            external_source="hautscene", source_url="https://hautscene.dk/event/1"
        )
        e2 = EventFactory.create(
            external_source="hautscene", source_url="https://hautscene.dk/event/2"
        )
        assert stable_uid(e1) != stable_uid(e2)

    def test_ical_is_valid_ical(self, client):
        EventFactory.create()
        resp = client.get(reverse("event_ical_feed"))
        from icalendar import Calendar

        # Should not raise
        cal = Calendar.from_ical(resp.content)
        assert cal is not None

    def test_ical_records_hit(self, client):
        client.get(reverse("event_ical_feed"))
        assert FeedHit.objects.filter(feed_type=FeedHit.ICAL).exists()

    def test_ical_hit_count_increments(self, client):
        client.get(reverse("event_ical_feed"))
        client.get(reverse("event_ical_feed"))
        total = sum(h.count for h in FeedHit.objects.filter(feed_type=FeedHit.ICAL))
        assert total >= 2


@pytest.mark.django_db
class TestEventICalSingleView:
    def test_returns_200(self, client):
        event = EventFactory.create()
        resp = client.get(reverse("event_ical_single", kwargs={"slug": event.slug}))
        assert resp.status_code == 200

    def test_content_type(self, client):
        event = EventFactory.create()
        resp = client.get(reverse("event_ical_single", kwargs={"slug": event.slug}))
        assert "calendar" in resp["Content-Type"]

    def test_begins_with_vcalendar(self, client):
        event = EventFactory.create()
        resp = client.get(reverse("event_ical_single", kwargs={"slug": event.slug}))
        assert resp.content.startswith(b"BEGIN:VCALENDAR")

    def test_contains_event_title(self, client):
        event = EventFactory.create(title="Tango Night")
        resp = client.get(reverse("event_ical_single", kwargs={"slug": event.slug}))
        assert b"Tango Night" in resp.content

    def test_contains_uid(self, client):
        event = EventFactory.create()
        resp = client.get(reverse("event_ical_single", kwargs={"slug": event.slug}))
        assert str(event.id).encode() in resp.content

    def test_contains_venue(self, client):
        event = EventFactory.create(
            venue_name="Dansehallerne", venue_address="Pasteursvej 20"
        )
        resp = client.get(reverse("event_ical_single", kwargs={"slug": event.slug}))
        assert b"Dansehallerne" in resp.content

    def test_nonexistent_slug_returns_404(self, client):
        resp = client.get(
            reverse("event_ical_single", kwargs={"slug": "no-such-event"})
        )
        assert resp.status_code == 404

    def test_content_disposition_contains_slug(self, client):
        event = EventFactory.create()
        resp = client.get(reverse("event_ical_single", kwargs={"slug": event.slug}))
        assert event.slug in resp["Content-Disposition"]

    def test_default_disposition_is_attachment(self, client):
        event = EventFactory.create()
        resp = client.get(reverse("event_ical_single", kwargs={"slug": event.slug}))
        assert resp["Content-Disposition"].startswith("attachment")

    def test_inline_disposition_when_requested(self, client):
        event = EventFactory.create()
        resp = client.get(
            reverse("event_ical_single", kwargs={"slug": event.slug}),
            {"inline": "1"},
        )
        assert resp.status_code == 200
        assert resp["Content-Disposition"] == "inline"
        assert resp.content.startswith(b"BEGIN:VCALENDAR")

    def test_is_valid_ical(self, client):
        event = EventFactory.create()
        resp = client.get(reverse("event_ical_single", kwargs={"slug": event.slug}))
        from icalendar import Calendar

        cal = Calendar.from_ical(resp.content)
        assert cal is not None

    def test_includes_dtend_when_end_datetime_set(self, client):
        event = EventFactory.create(
            end_datetime=timezone.now() + timezone.timedelta(days=7, hours=2)
        )
        resp = client.get(reverse("event_ical_single", kwargs={"slug": event.slug}))
        assert b"DTEND" in resp.content

    def test_dtend_defaults_to_one_hour_when_no_end_datetime(self, client):
        from icalendar import Calendar

        event = EventFactory.create(end_datetime=None)
        resp = client.get(reverse("event_ical_single", kwargs={"slug": event.slug}))
        cal = Calendar.from_ical(resp.content)
        vevent = next(iter(cal.walk("VEVENT")))
        assert vevent.decoded("DTEND") - vevent.decoded(
            "DTSTART"
        ) == timezone.timedelta(hours=1)

    def test_includes_source_url(self, client):
        event = EventFactory.create(source_url="https://example.com/event")
        resp = client.get(reverse("event_ical_single", kwargs={"slug": event.slug}))
        assert b"example.com/event" in resp.content


@pytest.mark.django_db
class TestRSSFeedFilters:
    def test_multi_category_filter(self, client):
        workshop = EventFactory.create(category="workshop")
        social = EventFactory.create(category="social")
        performance = EventFactory.create(category="performance")
        resp = client.get(
            reverse("event_rss_feed") + "?category=workshop&category=social"
        )
        assert str(workshop.title).encode() in resp.content
        assert str(social.title).encode() in resp.content
        assert str(performance.title).encode() not in resp.content

    def test_publisher_filter(self, client):
        user_a = UserFactory.create()
        user_b = UserFactory.create()
        event_a = EventFactory.create(submitted_by=user_a)
        event_b = EventFactory.create(submitted_by=user_b)
        resp = client.get(
            reverse("event_rss_feed") + f"?publisher={user_a.display_name_slug}"
        )
        assert str(event_a.title).encode() in resp.content
        assert str(event_b.title).encode() not in resp.content

    def test_multi_publisher_filter(self, client):
        user_a = UserFactory.create()
        user_b = UserFactory.create()
        user_c = UserFactory.create()
        event_a = EventFactory.create(submitted_by=user_a)
        event_b = EventFactory.create(submitted_by=user_b)
        event_c = EventFactory.create(submitted_by=user_c)
        url = (
            reverse("event_rss_feed")
            + f"?publisher={user_a.display_name_slug}&publisher={user_b.display_name_slug}"
        )
        resp = client.get(url)
        assert str(event_a.title).encode() in resp.content
        assert str(event_b.title).encode() in resp.content
        assert str(event_c.title).encode() not in resp.content

    def test_publisher_and_category_combined(self, client):
        user = UserFactory.create()
        match = EventFactory.create(submitted_by=user, category="workshop")
        wrong_category = EventFactory.create(submitted_by=user, category="social")
        wrong_publisher = EventFactory.create(category="workshop")
        url = (
            reverse("event_rss_feed")
            + f"?publisher={user.display_name_slug}&category=workshop"
        )
        resp = client.get(url)
        assert str(match.title).encode() in resp.content
        assert str(wrong_category.title).encode() not in resp.content
        assert str(wrong_publisher.title).encode() not in resp.content


@pytest.mark.django_db
class TestICalFeedFilters:
    def test_multi_category_filter(self, client):
        workshop = EventFactory.create(category="workshop")
        social = EventFactory.create(category="social")
        performance = EventFactory.create(category="performance")
        resp = client.get(
            reverse("event_ical_feed") + "?category=workshop&category=social"
        )
        assert str(workshop.title).encode() in resp.content
        assert str(social.title).encode() in resp.content
        assert str(performance.title).encode() not in resp.content

    def test_publisher_filter(self, client):
        user_a = UserFactory.create()
        user_b = UserFactory.create()
        event_a = EventFactory.create(submitted_by=user_a)
        event_b = EventFactory.create(submitted_by=user_b)
        resp = client.get(
            reverse("event_ical_feed") + f"?publisher={user_a.display_name_slug}"
        )
        assert str(event_a.title).encode() in resp.content
        assert str(event_b.title).encode() not in resp.content

    def test_multi_publisher_filter(self, client):
        user_a = UserFactory.create()
        user_b = UserFactory.create()
        user_c = UserFactory.create()
        event_a = EventFactory.create(submitted_by=user_a)
        event_b = EventFactory.create(submitted_by=user_b)
        event_c = EventFactory.create(submitted_by=user_c)
        url = (
            reverse("event_ical_feed")
            + f"?publisher={user_a.display_name_slug}&publisher={user_b.display_name_slug}"
        )
        resp = client.get(url)
        assert str(event_a.title).encode() in resp.content
        assert str(event_b.title).encode() in resp.content
        assert str(event_c.title).encode() not in resp.content

    def test_publisher_and_category_combined(self, client):
        user = UserFactory.create()
        match = EventFactory.create(submitted_by=user, category="workshop")
        wrong_category = EventFactory.create(submitted_by=user, category="social")
        wrong_publisher = EventFactory.create(category="workshop")
        url = (
            reverse("event_ical_feed")
            + f"?publisher={user.display_name_slug}&category=workshop"
        )
        resp = client.get(url)
        assert str(match.title).encode() in resp.content
        assert str(wrong_category.title).encode() not in resp.content
        assert str(wrong_publisher.title).encode() not in resp.content


@pytest.mark.django_db
class TestSubscribeView:
    def test_returns_200(self, client):
        resp = client.get(reverse("subscribe"))
        assert resp.status_code == 200

    def test_provides_category_choices(self, client):
        resp = client.get(reverse("subscribe"))
        assert resp.context["category_choices"] == EventCategory.choices
        assert len(resp.context["category_choices"]) == 7

    def test_community_users_not_listed_as_individual_publishers(self, client):
        user_a = UserFactory.create()
        user_b = UserFactory.create()
        EventFactory.create(submitted_by=user_a)
        EventFactory.create(submitted_by=user_b)
        resp = client.get(reverse("subscribe"))
        slugs = [p.display_name_slug for p in resp.context["publishers"]]
        # Regular users should not appear as individual publisher badges
        # They're represented by the "Community" badge instead
        assert user_a.display_name_slug not in slugs
        assert user_b.display_name_slug not in slugs
        # But has_community_publishers should be True
        assert resp.context["has_community_publishers"] is True

    def test_includes_system_accounts_in_publishers(self, client):
        system_user = UserFactory.create(is_system_account=True)
        EventFactory.create(submitted_by=system_user)
        resp = client.get(reverse("subscribe"))
        slugs = [p.display_name_slug for p in resp.context["publishers"]]
        assert system_user.display_name_slug in slugs

    def test_includes_active_system_account_with_no_events(self, client):
        """Forward-looking: an active publisher is listed even when it has no
        current events, since it may publish future ones."""
        system_user = UserFactory.create(is_system_account=True)
        resp = client.get(reverse("subscribe"))
        slugs = [p.display_name_slug for p in resp.context["publishers"]]
        assert system_user.display_name_slug in slugs

    def test_excludes_deactivated_system_account(self, client):
        """A disabled/retired publisher (is_active=False) is hidden — even if it
        still has events attributed to it."""
        system_user = UserFactory.create(is_system_account=True, is_active=False)
        EventFactory.create(submitted_by=system_user)
        resp = client.get(reverse("subscribe"))
        slugs = [p.display_name_slug for p in resp.context["publishers"]]
        assert system_user.display_name_slug not in slugs

    def test_no_community_badge_without_community_events(self, client):
        """The community badge depends on community-submitted events existing."""
        UserFactory.create(is_system_account=True)
        resp = client.get(reverse("subscribe"))
        assert resp.context["has_community_publishers"] is False


@pytest.mark.django_db
class TestFeedReviewFixes:
    def _ongoing(self, title):
        e = Event(
            title=title,
            start_datetime=timezone.now() - timezone.timedelta(days=1),
            end_datetime=timezone.now() + timezone.timedelta(days=1),
            venue_name="Festival Hall",
            category="performance",
        )
        e.save()
        return e

    def test_ical_includes_ongoing_event(self, client):
        self._ongoing("Running Festival")
        resp = client.get(reverse("event_ical_feed"))
        assert b"Running Festival" in resp.content

    def test_rss_includes_ongoing_event(self, client):
        self._ongoing("Running Festival")
        resp = client.get(reverse("event_rss_feed"))
        assert b"Running Festival" in resp.content

    def test_rss_excludes_event_that_has_ended(self, client):
        e = _past_event(title="Finished Run")
        e.end_datetime = e.start_datetime + timezone.timedelta(hours=2)
        e.save()
        resp = client.get(reverse("event_rss_feed"))
        assert b"Finished Run" not in resp.content

    def test_community_filter_includes_events_of_deleted_users(self, client):
        user = UserFactory.create()
        orphan = EventFactory.create(submitted_by=user, title="Orphaned Jam")
        user.delete()
        orphan.refresh_from_db()
        assert orphan.submitted_by is None
        scraped = EventFactory.create(
            submitted_by=UserFactory.create(is_system_account=True),
            title="Scraped Show",
        )
        resp = client.get(reverse("event_ical_feed") + "?publisher=community")
        assert b"Orphaned Jam" in resp.content
        assert str(scraped.title).encode() not in resp.content

    def test_ical_events_have_dtstamp(self, client):
        from icalendar import Calendar

        EventFactory.create()
        EventFactory.create()
        cal = Calendar.from_ical(client.get(reverse("event_ical_feed")).content)
        vevents = cal.walk("VEVENT")
        assert len(vevents) == 2
        assert all("DTSTAMP" in v for v in vevents)

    def test_single_event_ical_has_dtstamp(self, client):
        event = EventFactory.create()
        resp = client.get(reverse("event_ical_single", kwargs={"slug": event.slug}))
        assert b"DTSTAMP:" in resp.content

    def test_ical_has_refresh_hints(self, client):
        resp = client.get(reverse("event_ical_feed"))
        assert b"REFRESH-INTERVAL;VALUE=DURATION:P1D" in resp.content
        assert b"X-PUBLISHED-TTL:P1D" in resp.content


@pytest.mark.django_db
class TestSubscribeLinks:
    def test_subscribe_links_use_webcal(self, client):
        resp = client.get(reverse("subscribe"))
        assert resp.context["ical_url"] == "http://testserver/feed/events.ics"
        assert resp.context["ical_webcal_url"] == "webcal://testserver/feed/events.ics"
        assert resp.context["ical_google_url"] == (
            "https://calendar.google.com/calendar/r?"
            "cid=webcal%3A%2F%2Ftestserver%2Ffeed%2Fevents.ics"
        )
        assert b'href="webcal://testserver/feed/events.ics"' in resp.content

    def test_copy_does_not_recommend_import(self, client):
        resp = client.get(reverse("subscribe"))
        assert b"Import function" not in resp.content


@pytest.mark.django_db
class TestICalFeedCaching:
    def test_second_request_is_served_from_cache(self, client):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        EventFactory.create(title="Cached Event")
        first = client.get(reverse("event_ical_feed"))
        with CaptureQueriesContext(connection) as queries:
            second = client.get(reverse("event_ical_feed"))
        assert second.content == first.content
        assert b"Cached Event" in second.content
        # Only the feed-hit counter is written; no event query.
        assert not [q for q in queries if "events_event" in q["sql"]]
        assert FeedHit.objects.get(feed_type=FeedHit.ICAL).count == 2

    def test_cache_is_shared_by_parameter_order_and_ignores_junk(self, client):
        from django.core.cache import cache

        from events.feeds import _ical_feed_cache_key

        assert _ical_feed_cache_key(
            ["workshop", "performance"], ["b", "a"]
        ) == _ical_feed_cache_key(["performance", "workshop", "bogus"], ["a", "b"])
        assert _ical_feed_cache_key(["workshop"], []) != _ical_feed_cache_key([], [])
        client.get(reverse("event_ical_feed") + "?category=workshop")
        assert cache.get(_ical_feed_cache_key(["workshop"], [])) is not None

    def test_unknown_publishers_share_one_empty_feed(self, client):
        EventFactory.create(title="Some Event")
        url = reverse("event_ical_feed")
        with patch("events.feeds._render_ical_feed", wraps=_render_ical_feed) as render:
            for slug in ("nobody", "no-one", "%00", "a%20b"):
                resp = client.get(f"{url}?publisher={slug}")
                assert resp.status_code == 200
                assert b"BEGIN:VEVENT" not in resp.content
        assert render.call_count == 1

    def test_unknown_publisher_is_ignored_next_to_a_real_one(self, client):
        user = UserFactory.create()
        EventFactory.create(title="Real One", submitted_by=user)
        url = f"{reverse('event_ical_feed')}?publisher={user.display_name_slug}"
        first = client.get(url)
        with patch("events.feeds._render_ical_feed") as render:
            second = client.get(f"{url}&publisher=nobody")
        render.assert_not_called()
        assert b"Real One" in first.content
        assert second.content == first.content

    def test_only_uncached_builds_are_rate_limited(self, client, monkeypatch):
        monkeypatch.setattr("events.feeds.ICAL_FEED_BUILDS_PER_MINUTE", 1)
        monkeypatch.setattr("config.ratelimit.time.time", lambda: 1_000_000)
        url = reverse("event_ical_feed")
        assert client.get(url).status_code == 200
        assert client.get(url).status_code == 200
        blocked = client.get(f"{url}?category=workshop")
        assert blocked.status_code == 429
        assert blocked["Retry-After"] == "60"

    def test_sends_validators_and_max_age(self, client):
        resp = client.get(reverse("event_ical_feed"))
        assert resp["ETag"].startswith('"')
        assert resp["Last-Modified"].endswith("GMT")
        assert "max-age=300" in resp["Cache-Control"]

    def test_if_none_match_gets_304(self, client):
        EventFactory.create()
        etag = client.get(reverse("event_ical_feed"))["ETag"]
        resp = client.get(reverse("event_ical_feed"), HTTP_IF_NONE_MATCH=etag)
        assert resp.status_code == 304
        assert resp.content == b""
        assert resp["ETag"] == etag

    def test_if_modified_since_gets_304(self, client):
        last_modified = client.get(reverse("event_ical_feed"))["Last-Modified"]
        resp = client.get(
            reverse("event_ical_feed"), HTTP_IF_MODIFIED_SINCE=last_modified
        )
        assert resp.status_code == 304

    def test_stale_etag_gets_full_feed(self, client):
        resp = client.get(reverse("event_ical_feed"), HTTP_IF_NONE_MATCH='"stale"')
        assert resp.status_code == 200
        assert resp.content.startswith(b"BEGIN:VCALENDAR")
