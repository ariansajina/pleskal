import datetime
from io import StringIO

import pytest
from django.core.management import call_command
from django.utils import timezone

from analytics.models import DailyCount


@pytest.fixture
def counters(settings):
    settings.ANALYTICS_RETENTION_DAYS = 365
    today = timezone.localdate()
    for days, key in ((366, "old"), (365, "kept"), (0, "today")):
        DailyCount.objects.create(
            date=today - datetime.timedelta(days=days),
            kind=DailyCount.SEARCH,
            key=key,
            count=1,
        )


def _keys():
    return set(DailyCount.objects.values_list("key", flat=True))


@pytest.mark.django_db
@pytest.mark.usefixtures("counters")
class TestPurgeOldStats:
    def test_deletes_only_counters_past_retention(self):
        call_command("purge_old_stats", stdout=StringIO())
        assert _keys() == {"kept", "today"}

    def test_dry_run_deletes_nothing(self):
        out = StringIO()
        call_command("purge_old_stats", dry_run=True, stdout=out)
        assert "would delete 1" in out.getvalue()
        assert _keys() == {"old", "kept", "today"}

    def test_runs_as_part_of_run_scrapers(self, monkeypatch):
        from events.management.commands import run_scrapers

        monkeypatch.setattr(run_scrapers, "SOURCES", {})
        call_command("run_scrapers")
        assert _keys() == {"kept", "today"}
