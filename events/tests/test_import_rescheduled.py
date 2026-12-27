"""The importer updates an event in place when its source changes the date."""

import datetime
import json

import pytest
from django.core.management import call_command
from django.utils import timezone

from events.feeds import stable_uid
from events.models import Event

pytestmark = pytest.mark.django_db


def _at(days, hour):
    day = timezone.localdate() + datetime.timedelta(days=days)
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time(hour)))


@pytest.fixture
def run(tmp_path):
    def run(*starts, title="Show", **extra):
        path = tmp_path / "events.json"
        records = [
            {
                "title": title,
                "start_datetime": start.isoformat(),
                "venue_name": "Venue",
                "source_url": "https://example.dk/show",
                "category": "performance",
                **extra,
            }
            for start in starts
        ]
        path.write_text(json.dumps(records))
        call_command("import_events", "hautscene", str(path))
        return {e.start_datetime: e for e in Event.objects.all()}

    return run


def test_new_time_keeps_url_and_uid(run, client):
    (before,) = run(_at(30, 0)).values()
    uid = stable_uid(before)
    (after,) = run(_at(30, 19)).values()
    assert (after.pk, after.slug) == (before.pk, before.slug)
    assert after.start_datetime == _at(30, 19)
    assert stable_uid(after) == uid
    assert client.get(before.get_absolute_url()).status_code == 200
    # A second change keeps the original UID.
    (again,) = run(_at(33, 20)).values()
    assert again.pk == before.pk
    assert stable_uid(again) == uid


def test_times_added_to_every_date_of_a_show(run):
    before = run(_at(30, 0), _at(31, 0), _at(32, 0))
    after = run(_at(30, 19), _at(31, 20), _at(32, 15))
    for days, hour in ((30, 19), (31, 20), (32, 15)):
        assert after[_at(days, hour)].pk == before[_at(days, 0)].pk
    assert len(after) == 3


def test_ambiguous_changes_are_not_paired(run):
    before = run(_at(30, 19), _at(31, 19))
    after = run(_at(40, 19), _at(41, 19))
    assert not {e.pk for e in before.values()} & {e.pk for e in after.values()}
    assert len(after) == 2


def test_another_title_is_another_event(run):
    (before,) = run(_at(30, 19)).values()
    (after,) = run(_at(30, 20), title="Different").values()
    assert after.pk != before.pk


def test_todays_untimed_date_gets_its_time(run):
    (before,) = run(_at(0, 0)).values()
    (after,) = run(_at(0, 23)).values()
    assert after.pk == before.pk


def test_date_reusing_a_vacated_start_gets_its_own_uid(run):
    (moved,) = run(_at(30, 17)).values()
    run(_at(30, 20))
    after = run(_at(30, 17), _at(30, 20))
    assert after[_at(30, 20)].pk == moved.pk
    assert stable_uid(after[_at(30, 17)]) != stable_uid(after[_at(30, 20)])


def test_failed_reschedule_leaves_no_event_at_the_old_date(run):
    run(_at(30, 19))
    other = Event.objects.create(
        title="Show", venue_name="Venue", start_datetime=_at(30, 20)
    )
    after = run(_at(30, 20))
    assert [e.pk for e in after.values()] == [other.pk]
