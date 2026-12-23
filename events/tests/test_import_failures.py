"""Scraped records that can't be imported are reported, not just logged."""

import datetime
from dataclasses import replace
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from events.management.commands import run_scrapers
from events.models import Event
from events.tests.factories import EventFactory
from scrapers.registry import SOURCES

START = (timezone.now() + datetime.timedelta(days=10)).replace(microsecond=0)


def _record(title="Show", **kwargs):
    return {
        "title": title,
        "description": "",
        "start_datetime": START.isoformat(),
        "venue_name": "HAUT scene",
        "source_url": f"https://hautscene.dk/{title.lower()}",
        "category": "performance",
        **kwargs,
    }


@pytest.fixture
def run(monkeypatch):
    """Run the scraper over the given records; return (summary, Sentry messages)."""

    def _run(*records, **options):
        fake = replace(
            SOURCES["hautscene"], scrape=lambda **kw: list(records), scrape_kwargs={}
        )
        monkeypatch.setattr(run_scrapers, "SOURCES", {"hautscene": fake})
        out = StringIO()
        with patch(
            "events.management.commands.base_import.sentry_sdk.capture_message"
        ) as capture:
            call_command("run_scrapers", stdout=out, stderr=StringIO(), **options)
        return out.getvalue(), [c.args[0] for c in capture.call_args_list]

    return _run


@pytest.mark.django_db
class TestImportFailures:
    def test_clean_import_reports_nothing(self, run):
        out, messages = run(_record())
        assert messages == []
        assert "NOT IMPORTED" not in out

    @pytest.mark.parametrize(
        "bad",
        [
            {"start_datetime": "soon"},
            {"end_datetime": "later"},
            {"source_url": "javascript:alert(1)"},
            {"venue_name": "x" * 500},
        ],
    )
    def test_bad_record_is_reported_and_the_rest_imported(self, run, bad):
        out, messages = run(_record(), _record("Broken", **bad))
        assert messages == ["1 event(s) from 'hautscene' could not be imported"]
        assert "1 NOT IMPORTED" in out
        assert [e.title for e in Event.objects.all()] == ["Show"]

    def test_dry_run_does_not_alert(self, run):
        _, messages = run(_record("Broken", start_datetime="soon"), dry_run=True)
        assert messages == []

    def test_event_already_posted_by_a_user_is_a_duplicate(self, run):
        EventFactory.create(title="Show", start_datetime=START, venue_name="HAUT scene")
        out, messages = run(_record())
        assert messages == []
        assert "NOT IMPORTED" not in out
        assert Event.objects.count() == 1

    def test_event_blocked_by_a_draft_is_reported(self, run):
        EventFactory.create(
            title="Show", start_datetime=START, venue_name="HAUT scene", is_draft=True
        )
        _, messages = run(_record())
        assert len(messages) == 1
