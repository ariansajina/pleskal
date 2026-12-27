"""Delete daily statistics older than ANALYTICS_RETENTION_DAYS.

Covers every DailyCount kind (page views, visitors, referrers, searches,
filters, calendar downloads), so what visitors typed into search isn't kept
indefinitely. Runs daily as a step of run_scrapers.
"""

import datetime

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from analytics.models import DailyCount


class Command(BaseCommand):
    help = "Delete daily statistics past their retention period."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be deleted without deleting anything.",
        )

    def handle(self, *args, **options):
        days = settings.ANALYTICS_RETENTION_DAYS
        cutoff = timezone.localdate() - datetime.timedelta(days=days)
        old = DailyCount.objects.filter(date__lt=cutoff)
        if options["dry_run"]:
            self.stdout.write(
                self.style.WARNING(
                    f"Dry run — would delete {old.count()} daily counter(s) "
                    f"older than {days} days."
                )
            )
            return
        deleted, _ = old.delete()
        self.stdout.write(
            self.style.SUCCESS(
                f"Deleted {deleted} daily counter(s) older than {days} days."
            )
        )
