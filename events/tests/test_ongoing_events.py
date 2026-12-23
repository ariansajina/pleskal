"""Events stay listed as upcoming until they end."""

import datetime

import pytest
from django.urls import reverse
from django.utils import timezone

from accounts.tests.factories import UserFactory
from events.models import Event, current_events_q, past_events_q

from .factories import EventFactory

pytestmark = pytest.mark.django_db
DAY = datetime.timedelta(days=1)
HOUR = datetime.timedelta(hours=1)


def _midnight(days=0):
    day = timezone.localdate() + days * DAY
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time()))


@pytest.fixture
def residency():
    return EventFactory.create(
        title="Long Residency", start_datetime=_midnight(-5), end_datetime=_midnight(6)
    )


def _listed(client, title="Long Residency", **params):
    return title in client.get(reverse("event_list"), params).content.decode()


def test_running_event_is_upcoming_not_past(client, residency):
    assert _listed(client)
    assert not _listed(client, past="1")
    assert "Ongoing" in client.get(reverse("event_list")).content.decode()


def test_date_filter_matches_days_the_event_runs(client, residency):
    def between(first, last):
        today = timezone.localdate()
        return _listed(
            client, date_from=today + first * DAY, date_to=today + last * DAY
        )

    assert between(1, 2)
    assert between(-3, -2)
    assert not between(-9, -6)
    assert not between(6, 8)  # ended at midnight before the first day


def test_past_range_keeps_date_headings(client, residency):
    page = client.get(
        reverse("event_list"),
        {"date_from": timezone.localdate() - 7 * DAY, "date_to": timezone.localdate()},
    ).content.decode()
    assert "Long Residency" in page
    assert "Ongoing" not in page


def test_night_out_is_not_listed_the_next_day(client):
    EventFactory.create(
        title="Night Out",
        start_datetime=_midnight(2) + 22 * HOUR,
        end_datetime=_midnight(3) + 2 * HOUR,
    )
    first, second = (timezone.localdate() + n * DAY for n in (2, 3))
    assert _listed(client, "Night Out", date_from=first, date_to=first)
    assert not _listed(client, "Night Out", date_from=second, date_to=second)


def test_publisher_pages_count_running_events(client):
    publisher = UserFactory.create(display_name="Venue X")
    now = timezone.now()
    EventFactory.create(
        title="Running",
        submitted_by=publisher,
        start_datetime=now - DAY,
        end_datetime=now + DAY,
    )
    EventFactory.create(
        title="Over",
        submitted_by=publisher,
        start_datetime=now - 3 * DAY,
        end_datetime=now - 2 * DAY,
    )
    url = reverse("publisher_profile", kwargs={"slug": publisher.display_name_slug})
    assert "Running" in client.get(url).content.decode()
    past = client.get(url, {"past": "1"}).content.decode()
    assert "Over" in past
    assert "Running" not in past
    (row,) = client.get(reverse("publisher_list")).context["publishers"]
    assert row.upcoming_count == 1


def test_current_and_past_are_complements_and_match_is_over():
    now = _midnight() + 12 * HOUR
    cases = {
        "future": (now + HOUR, None),
        "starts now": (now, None),
        "started, no end": (now - HOUR, None),
        "running": (now - HOUR, now + HOUR),
        "ends now": (now - HOUR, now),
        "over": (now - 3 * HOUR, now - HOUR),
        "untimed today": (_midnight(), None),
        "untimed yesterday": (_midnight(-1), None),
    }
    for title, (start, end) in cases.items():
        EventFactory.create(title=title, start_datetime=start, end_datetime=end)

    def titles(q):
        return set(Event.objects.filter(q).values_list("title", flat=True))

    current = titles(current_events_q(now))
    assert current == {"future", "starts now", "running", "untimed today"}
    assert titles(past_events_q(now)) == set(cases) - current
    assert {e.title for e in Event.objects.all() if not e.is_over(now)} == current
