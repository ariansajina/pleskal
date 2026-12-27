"""Migration 0013 removes the drafts deleted accounts left behind."""

from importlib import import_module

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection
from django.utils import timezone

from events.models import Event, EventSeries
from events.tests.factories import EventFactory

migration = import_module("events.migrations.0013_delete_ownerless_drafts")


@pytest.fixture
def migrate(settings, tmp_path, django_capture_on_commit_callbacks):
    settings.MEDIA_ROOT = tmp_path

    def _migrate():
        # The historical models the migration really gets carry no signals.
        from django.db.migrations.loader import MigrationLoader

        state = MigrationLoader(connection).project_state(
            ("events", "0012_event_ical_uid")
        )
        with django_capture_on_commit_callbacks(execute=True):
            migration.delete_ownerless_drafts(state.apps, None)

    return _migrate


def _draft(**kwargs):
    return EventFactory.create(submitted_by=None, is_draft=True, **kwargs)


def _with_image(event, name):
    if not default_storage.exists(name):
        default_storage.save(name, ContentFile(b"x"))
    Event.objects.filter(pk=event.pk).update(image=name)


@pytest.mark.django_db
class TestDeleteOwnerlessDrafts:
    def test_only_ownerless_user_drafts_are_deleted(self, migrate):
        _draft()
        kept = {
            EventFactory.create(is_draft=True).pk,
            EventFactory.create(submitted_by=None).pk,
            _draft(external_source="hautscene").pk,
        }
        migrate()
        assert set(Event.objects.values_list("pk", flat=True)) == kept

    def test_images_go_too_unless_shared(self, migrate):
        _with_image(_draft(), "events/own.webp")
        _with_image(_draft(), "events/shared.webp")
        _with_image(EventFactory.create(), "events/shared.webp")
        migrate()
        assert not default_storage.exists("events/own.webp")
        assert default_storage.exists("events/shared.webp")

    def test_emptied_series_are_deleted(self, migrate):
        emptied, kept = (
            EventSeries.objects.create(dtstart=timezone.now()) for _ in range(2)
        )
        _draft(series=emptied)
        _draft(series=kept)
        EventFactory.create(series=kept)
        migrate()
        assert set(EventSeries.objects.all()) == {kept}

    def test_nothing_to_delete(self, migrate):
        event = EventFactory.create()
        migrate()
        assert Event.objects.get() == event
