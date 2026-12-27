"""Delete drafts left behind by deleted accounts.

Deleting an account while keeping its events used to keep the drafts too, with
no owner. Only an owner can open a draft, so nobody could reach them. Account
deletion now removes drafts itself; this clears the existing ones, once.
"""

from functools import partial

from django.db import migrations, transaction

FILE_FIELDS = ("image", "thumbnail")


def delete_ownerless_drafts(apps, schema_editor):
    Event = apps.get_model("events", "Event")
    EventSeries = apps.get_model("events", "EventSeries")

    drafts = Event.objects.filter(
        is_draft=True, submitted_by__isnull=True, external_source=""
    )
    # The signals that clean up files and empty series don't fire for
    # historical models, so do both here.
    files = {
        (field, getattr(event, field).name)
        for event in drafts.only(*FILE_FIELDS)
        for field in FILE_FIELDS
        if getattr(event, field)
    }
    series_ids = set(
        drafts.filter(series__isnull=False).values_list("series_id", flat=True)
    )

    deleted, _ = drafts.delete()
    EventSeries.objects.filter(pk__in=series_ids, occurrences__isnull=True).delete()

    for field, name in files:
        # Another event may share the file.
        if Event.objects.filter(**{field: name}).exists():
            continue
        storage = Event._meta.get_field(field).storage
        # After the commit, so a rollback can't lose files; robust, so a
        # storage error is logged instead of failing the deploy.
        transaction.on_commit(partial(storage.delete, name), robust=True)

    if deleted:
        print(f" deleted {deleted} ownerless draft(s)", end="")


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0012_event_ical_uid"),
    ]

    operations = [
        migrations.RunPython(
            delete_ownerless_drafts, migrations.RunPython.noop, elidable=True
        ),
    ]
