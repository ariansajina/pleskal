"""Shared base class for event import management commands.

All scrapers produce a JSON file with the same schema.  This base class
handles loading that file, upserting events into the database, and stale
deletion.  The generic ``import_events`` command resolves the per-source
attributes (external_source, default_json_file, default_venue_name,
category_scope, allowed_image_domains) from ``scrapers.registry`` before
delegating to ``handle()``.
"""

import datetime
import hashlib
import io
import json
import math
import os
import urllib.request
from collections import defaultdict
from pathlib import Path

import sentry_sdk
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from django.utils import timezone

from events.feeds import stable_uid
from events.geocoding import geocode
from events.models import (
    MAX_PRICE_NOTE_LENGTH,
    MAX_SOURCE_URL_LENGTH,
    MAX_TITLE_LENGTH,
    MAX_VENUE_LENGTH,
    Event,
    EventCategory,
)
from events.series import link_scraped_series
from events.translation import DescriptionResult, process_description
from events.validators import validate_url_scheme
from scrapers.base import is_cancelled_title

# If a scraper returns fewer than this fraction of a source's existing future
# events, stale deletion is skipped — a near-empty result is more likely a
# broken scraper than a real drop in events. Legitimate source retirement goes
# through --force-delete instead (see run_scrapers._cleanup_source).
STALE_DELETION_MIN_RATIO = 0.5
# Below this many existing future events, the ratio check is too noisy to be
# useful (a source with 2 events going to 0 is a normal, small event calendar
# emptying out, not evidence of scraper breakage) — skip the guard entirely.
STALE_DELETION_GUARD_MIN_EXISTING = 4


def _validate_field_lengths(rec: dict, title_for_log: str) -> tuple[bool, str | None]:
    """
    Validate that string fields don't exceed their max_length constraints.
    Returns (is_valid, error_message).
    """
    field_limits = {
        "title": MAX_TITLE_LENGTH,
        "venue_name": MAX_VENUE_LENGTH,
        "venue_address": MAX_VENUE_LENGTH,
        "price_note": MAX_PRICE_NOTE_LENGTH,
        "source_url": MAX_SOURCE_URL_LENGTH,
    }

    for field, max_length in field_limits.items():
        value = rec.get(field, "")
        if isinstance(value, str) and len(value) > max_length:
            return (
                False,
                (
                    f"Field '{field}' exceeds max length of {max_length} "
                    f"({len(value)} chars): {value[:100]}..."
                ),
            )

    return True, None


# Map scraper category strings → EventCategory values (shared across all scrapers)
CATEGORY_MAP = {
    "performance": EventCategory.PERFORMANCE,
    "talk": EventCategory.TALK,
    "workshop": EventCategory.WORKSHOP,
    "worksharing": EventCategory.WORKSHARING,
    "openpractice": EventCategory.OPENPRACTICE,
    "social": EventCategory.SOCIAL,
    "other": EventCategory.OTHER,
}


def _parse_dt(iso_str: str) -> datetime.datetime:
    """Parse an ISO 8601 string (with timezone) into an aware datetime."""
    return datetime.datetime.fromisoformat(iso_str)


MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 20 MB; mirrors the image upload cap


def _host_allowed(host: str, allowed_domains: frozenset[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in allowed_domains)


class _AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse to follow a redirect whose target host isn't in the allowlist.

    ``urllib.request.urlopen`` follows redirects transparently, which would
    otherwise let a compromised/misconfigured venue site redirect the scraper
    off the allowlisted domain (e.g. to an internal endpoint).
    """

    def __init__(self, allowed_domains: frozenset[str]):
        self.allowed_domains = allowed_domains

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        from urllib.parse import urlparse

        host = urlparse(newurl).hostname or ""
        if not _host_allowed(host, self.allowed_domains):
            raise OSError(f"Redirect to non-allowlisted host '{host}' blocked")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download_image(
    url: str, allowed_domains: frozenset[str] = frozenset()
) -> tuple[str, bytes] | None:
    """
    Download an image from *url* and return (filename, bytes).
    Returns None on any error. Redirects to hosts outside *allowed_domains*
    are refused (SSRF mitigation); an empty frozenset (the default) matches no
    host, so it blocks every redirect rather than skipping the check — pass
    the caller's real allowlist to permit redirects within it.
    """
    if not url or not url.startswith("https://"):
        return None
    try:
        req = urllib.request.Request(  # noqa: S310
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; pleskalScraper/1.0)"},
        )
        opener = urllib.request.build_opener(
            _AllowlistedRedirectHandler(allowed_domains)
        )
        with opener.open(req, timeout=20) as resp:
            data = resp.read(MAX_DOWNLOAD_BYTES + 1)
        if len(data) > MAX_DOWNLOAD_BYTES:
            return None
        filename = os.path.basename(url.split("?")[0]) or "image.jpg"
        return filename, data
    except Exception:
        return None


class BaseEventImportCommand(BaseCommand):
    """
    Base class for event import management commands.

    The following attributes must be set (by a subclass, or per-instance as
    ``import_events`` does from the scraper registry) before handle() runs:
        external_source   – the value stored in Event.external_source
        default_json_file – fallback for the positional json_file arg
        default_venue_name – fallback venue name when the record omits it
        allowed_image_domains – frozenset of hostnames (e.g. "example.dk") from
            which this importer is permitted to download images. Subdomains are
            accepted automatically (e.g. "example.dk" also allows
            "images.example.dk"). An empty frozenset blocks all image downloads.
    """

    external_source: str
    default_json_file: str
    default_venue_name: str
    # Optional: restrict upsert/delete to events whose category is in this set.
    # Use this when multiple importers share the same external_source but cover
    # different categories (e.g. dansehallerne vs dansehallerne_workshops).
    category_scope: list[str] | None = None
    # Allowlist of domains from which images may be downloaded (SSRF mitigation).
    # Subclasses must declare this explicitly; no downloads are performed when empty.
    allowed_image_domains: frozenset[str] = frozenset()

    def add_arguments(self, parser):
        parser.add_argument(
            "json_file",
            nargs="?",
            default=None,
            help=(
                "Path to the JSON file produced by the scraper "
                "(default: the source's <name>_events.json)"
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would happen without writing to the database.",
        )
        parser.add_argument(
            "--no-delete",
            action="store_true",
            help="Do not delete stale events that are absent from the JSON.",
        )
        parser.add_argument(
            "--force-delete",
            action="store_true",
            help=(
                "Bypass the sanity-threshold guard and delete all stale events "
                "even if the incoming set looks implausibly small (e.g. source "
                "retirement, which imports an empty event list on purpose)."
            ),
        )
        parser.add_argument(
            "--skip-images",
            action="store_true",
            help="Do not download or update event images.",
        )
        parser.add_argument(
            "--skip-translation",
            action="store_true",
            help="Do not detect the language of or translate descriptions.",
        )

    # Records the last run couldn't import, as "title: reason" lines. Read by
    # run_scrapers for its summary.
    failures: list[str]

    def _record_failure(self, label: str, title: str, reason) -> None:
        self.stderr.write(f"  {label} {title}: {reason}")
        self.failures.append(f"{title}: {reason}")

    def _report_failures(self) -> None:
        """Tell Sentry which records were left out (no-op without a DSN).

        Each failed record is skipped so the rest still import, which makes
        the run look fine while events are missing from the calendar.
        """
        if not self.failures:
            return
        with sentry_sdk.new_scope() as scope:
            scope.set_tag("scraper", self.external_source)
            # One issue per source, whatever the count.
            scope.fingerprint = ["import-failures", self.external_source]
            scope.set_context("failures", {"events": self.failures[:20]})
            sentry_sdk.capture_message(
                f"{len(self.failures)} event(s) from '{self.external_source}' "
                "could not be imported",
                level="warning",
            )

    @staticmethod
    def _already_listed(rec: dict, start, venue_name: str) -> bool:
        """Whether the calendar already shows this very event.

        Title, start and venue are unique, so an event someone posted by hand,
        or that another source lists, blocks the scraped copy. That's a
        duplicate rather than a missing event, unless the other one is a draft.
        """
        return Event.objects.filter(
            title=rec["title"],
            start_datetime=start,
            venue_name=venue_name,
            is_draft=False,
        ).exists()

    def handle(self, *args, **options):
        from django.contrib.auth import get_user_model

        user_model = get_user_model()
        system_user = user_model.objects.filter(
            is_system_account=True, display_name_slug=self.external_source
        ).first()

        json_path = Path(options["json_file"] or self.default_json_file)
        if not json_path.exists():
            raise CommandError(f"File not found: {json_path}")

        self.failures = []
        dry_run = options["dry_run"]
        no_delete = options["no_delete"]
        force_delete = options["force_delete"]
        skip_images = options["skip_images"]
        skip_translation = options.get("skip_translation", False)

        try:
            records = json.loads(json_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise CommandError(f"Invalid JSON in {json_path}: {exc}") from exc

        if not isinstance(records, list):
            raise CommandError(
                "JSON file must contain a top-level list of event objects."
            )

        self.stdout.write(f"Loaded {len(records)} records from {json_path}")

        # Build a lookup: (source_url, start_datetime_utc) → record
        # Normalize start_datetime to UTC so keys match regardless of the
        # timezone offset in the scraped JSON vs. what Django stores in the DB.
        incoming: dict[tuple[str, datetime.datetime], dict] = {}
        cancelled = malformed = 0
        for rec in records:
            # A cancelled event stays listed on the venue's site with a marked
            # title. Leaving it out of the incoming set keeps it off the
            # calendar, and lets stale deletion remove a copy imported before
            # the venue called it off.
            if is_cancelled_title(str(rec.get("title", ""))):
                self.stdout.write(f"  SKIP (cancelled) {str(rec['title'])[:60]}")
                cancelled += 1
                continue
            try:
                start_dt_utc = _parse_dt(rec["start_datetime"]).astimezone(datetime.UTC)
            except ValueError as exc:
                self._record_failure(
                    "SKIP (bad datetime)", str(rec.get("title", "?")), exc
                )
                malformed += 1
                continue
            key = (rec["source_url"], start_dt_utc)
            incoming[key] = rec

        # Existing events for this source in DB, keyed the same way.
        existing_qs = Event.objects.filter(external_source=self.external_source)
        if self.category_scope is not None:
            category_values = [
                CATEGORY_MAP[c] for c in self.category_scope if c in CATEGORY_MAP
            ]
            existing_qs = existing_qs.filter(category__in=category_values)
        existing: dict[tuple[str, datetime.datetime], Event] = {
            (e.source_url, e.start_datetime.astimezone(datetime.UTC)): e
            for e in existing_qs
        }

        # Secondary index used when a source changes an event's URL (e.g. a CMS
        # moving off a section-scoped route). It lets the upsert below
        # recognise the incoming record as the same event and rewrite its
        # source_url, rather than read it as "old event deleted, new event
        # created" — which, given the unique_event_title_start_datetime_venue
        # constraint, can't even happen in one pass: the create collides with
        # the row that stale deletion is about to remove, so the event drops
        # off the site until the next run. Title + start + venue is the
        # constraint's own key, so it identifies at most one existing event.
        moved_index: dict[tuple[str, datetime.datetime, str], Event] = {
            (str(event.title), start_key, str(event.venue_name)): event
            for (_src, start_key), event in existing.items()
        }
        # Keys of existing events re-matched this way; excluded from stale
        # deletion so the event isn't deleted right after being updated.
        rematched: set[tuple[str, datetime.datetime]] = set()

        # Dates whose start changed at the source: the existing event is
        # updated, keeping its URL, instead of being deleted and recreated.
        rescheduled = self._match_rescheduled(existing, incoming, moved_index)

        def find_existing(key, rec) -> Event | None:
            if key in existing:
                return existing[key]
            if key in rescheduled:
                return existing[rescheduled[key]]
            return self._moved_event(rec, key[1], moved_index, incoming, rematched)

        created = updated = deleted = 0
        skipped = cancelled + malformed

        # ── Resolve images up front, outside any DB transaction ─────────────
        # Downloading + uploading images is network I/O (up to 20s per image);
        # doing it before the transaction opens (rather than inside the
        # per-event atomic block) means a slow image never holds a Postgres
        # transaction open.
        #
        # An event's image is (re)resolved when it has none yet or when the
        # source now serves a different image URL than the stored one came
        # from — venues often publish an "image coming soon" placeholder and
        # swap in the real image later. Resolutions are memoized per URL, as
        # the performances of one production share an image.
        image_names: dict[tuple[str, datetime.datetime], str | None] = {}
        resolved_images: dict[str, str | None] = {}
        if not dry_run and not skip_images:
            for key, rec in incoming.items():
                existing_event = find_existing(key, rec)
                image_url = rec.get("image_url", "")
                if not image_url or (
                    existing_event is not None
                    and existing_event.image.name
                    and existing_event.image_source_url == image_url
                ):
                    continue
                if image_url not in resolved_images:
                    resolved_images[image_url] = self._resolve_image_storage_name(
                        image_url
                    )
                image_names[key] = resolved_images[image_url]

        # ── Pre-resolve venue coordinates up front, outside any DB transaction ──
        # Event.save() geocodes synchronously via Nominatim (1.1s+ per call,
        # serialized by a global rate limit); doing that inline inside the
        # transaction below would hold a Postgres transaction open for the
        # whole import. Warming the shared geocode cache here — deduped by
        # query, since most records share a venue — means the per-event
        # save() inside the transaction hits the cache instead of the
        # network, mirroring the image pre-resolution above.
        if not dry_run and getattr(settings, "GEOCODING_ENABLED", True):
            geocode_queries: set[str] = set()
            for key, rec in incoming.items():
                existing_event = find_existing(key, rec)
                venue_name = rec.get("venue_name", self.default_venue_name)
                venue_address = rec.get("venue_address", "")
                needs_geocode = existing_event is None or (
                    existing_event.venue_name != venue_name
                    or existing_event.venue_address != venue_address
                )
                if needs_geocode and venue_name:
                    probe = Event(venue_name=venue_name, venue_address=venue_address)
                    geocode_queries.add(probe._build_geocode_query())
            for query in geocode_queries:
                geocode(query)

        # ── Language detection + translation, outside any DB transaction ──
        # Translating is CPU-bound (a second or two per description), so like
        # the pre-passes above it runs before the transaction opens. Only new
        # or changed descriptions, or ones never processed, are handled;
        # process_description memoizes, so the many performances sharing one
        # description are processed once.
        translations: dict[tuple[str, datetime.datetime], DescriptionResult] = {}
        if (
            not dry_run
            and not skip_translation
            and getattr(settings, "TRANSLATION_ENABLED", False)
        ):
            for key, rec in incoming.items():
                existing_event = find_existing(key, rec)
                description = rec.get("description", "")
                if (
                    existing_event is not None
                    and existing_event.description == description
                    and existing_event.description_language
                ):
                    continue
                translations[key] = process_description(description)

        # Every event this run leaves in place for an incoming record, so
        # the dates of one show can be linked into a series afterwards.
        imported: list[Event] = []

        with transaction.atomic():
            # ── Upsert ────────────────────────────────────────────────────────
            for key, rec in incoming.items():
                source_url, start_dt_utc = key
                event_title = rec.get("title", "?")

                # Validate field lengths first
                is_valid, validation_error = _validate_field_lengths(rec, event_title)
                if not is_valid:
                    self._record_failure(
                        "SKIP (field length)", event_title, validation_error
                    )
                    skipped += 1
                    continue
                # The model's scheme validator only runs on form input; a
                # scraped javascript:/data: link would otherwise be stored and
                # rendered as the event's source link.
                try:
                    validate_url_scheme(source_url)
                except ValidationError:
                    self._record_failure(
                        "SKIP (source_url scheme)", event_title, source_url[:100]
                    )
                    skipped += 1
                    continue

                try:
                    start_dt = _parse_dt(rec["start_datetime"])
                    end_dt = (
                        _parse_dt(rec["end_datetime"])
                        if rec.get("end_datetime")
                        else None
                    )
                except ValueError as exc:
                    self._record_failure("SKIP (bad datetime)", event_title, exc)
                    skipped += 1
                    continue

                category = CATEGORY_MAP.get(
                    rec.get("category", ""), EventCategory.OTHER
                )

                fields = {
                    "title": rec["title"],
                    "description": rec.get("description", ""),
                    "start_datetime": start_dt,
                    "end_datetime": end_dt,
                    "venue_name": rec.get("venue_name", self.default_venue_name),
                    "venue_address": rec.get("venue_address", ""),
                    "category": category,
                    "is_free": rec.get("is_free", False),
                    "is_wheelchair_accessible": rec.get(
                        "is_wheelchair_accessible", False
                    ),
                    "price_note": rec.get("price_note", ""),
                    "source_url": source_url,
                    "external_source": self.external_source,
                    "submitted_by": system_user,
                }

                event = existing.get(key)
                if event is None and key in rescheduled:
                    event = existing[rescheduled[key]]
                    rematched.add(rescheduled[key])
                elif event is None:
                    event = self._claim_moved_event(
                        rec, start_dt_utc, moved_index, incoming, rematched
                    )
                if event is not None and key not in existing and not event.ical_uid:
                    # The UID is derived from the key that's about to change.
                    event.ical_uid = stable_uid(event)  # ty: ignore[invalid-assignment]
                fields.update(
                    self._description_language_fields(
                        translations.get(key), event, fields["description"]
                    )
                )
                if event is not None:
                    changed = any(getattr(event, k) != v for k, v in fields.items())
                    # An unchanged event that's still missing an image (backfill
                    # case), or whose source image changed, needs to attach
                    # image_name too — otherwise the image
                    # resolved in the pre-pass above is downloaded/uploaded to
                    # storage every single import run and never attached to
                    # anything, wasting bandwidth and leaving an orphaned R2
                    # object each time.
                    image_name = image_names.get(key)

                    if changed or image_name:
                        if dry_run:
                            self.stdout.write(f"  UPDATE  {rec['title'][:60]}")
                        else:
                            try:
                                with transaction.atomic():
                                    for k, v in fields.items():
                                        setattr(event, k, v)
                                    if image_name:
                                        event.image.name = image_name
                                        event.image_source_url = rec["image_url"]
                                    event.save()
                                self.stdout.write(
                                    self.style.SUCCESS(
                                        f"  UPDATED  {rec['title'][:60]}"
                                    )
                                )
                            except Exception as exc:
                                self._record_failure(
                                    "FAILED (update)", event_title, exc
                                )
                                # Its old start is no longer listed, so it
                                # mustn't be kept there.
                                rematched.discard(rescheduled.get(key, key))
                                skipped += 1
                                continue
                        updated += 1
                    else:
                        skipped += 1
                    imported.append(event)
                else:
                    if dry_run:
                        self.stdout.write(f"  CREATE  {rec['title'][:60]}")
                    else:
                        try:
                            with transaction.atomic():
                                event = Event(**fields)
                                image_name = image_names.get(key)
                                if image_name:
                                    event.image.name = image_name
                                    event.image_source_url = rec["image_url"]
                                if Event.objects.filter(
                                    ical_uid=stable_uid(event)
                                ).exists():
                                    # An event since moved off this start time
                                    # still uses the UID derived from it.
                                    event.ical_uid = f"{event.id}@pleskal.dk"  # ty: ignore[invalid-assignment]
                                event.save()
                            self.stdout.write(
                                self.style.SUCCESS(f"  CREATED  {rec['title'][:60]}")
                            )
                        except Exception as exc:
                            if isinstance(exc, IntegrityError) and self._already_listed(
                                rec, start_dt, fields["venue_name"]
                            ):
                                self.stdout.write(
                                    f"  SKIP (already listed) {event_title}"
                                )
                            else:
                                self._record_failure(
                                    "FAILED (create)", event_title, exc
                                )
                            skipped += 1
                            continue
                        imported.append(event)
                    created += 1

            # ── Series: one card for a show with several dates ───────────────
            if not dry_run:
                link_scraped_series(self.external_source, imported)

            # ── Stale deletion ────────────────────────────────────────────────
            if not no_delete and self._stale_deletion_is_safe(
                existing, incoming, force_delete
            ):
                # Only upcoming events can be stale. Scrapers list what's
                # coming up, so an event that has already started drops out of
                # the incoming set by itself; that's no sign it was cancelled,
                # and past events are left to the retention purge
                # (purge_expired_events) instead.
                now = timezone.now()
                stale_keys = {
                    key
                    for key in set(existing) - set(incoming) - rematched
                    if key[1] >= now  # key[1] is start_dt_utc
                }
                for key in stale_keys:
                    event = existing[key]
                    title_str = str(event.title)
                    if dry_run:
                        self.stdout.write(
                            self.style.WARNING(f"  DELETE  {title_str[:60]}")
                        )
                    else:
                        event.delete()
                        self.stdout.write(
                            self.style.WARNING(f"  DELETED  {title_str[:60]}")
                        )
                    deleted += 1

            if dry_run:
                # Rollback everything — we're just previewing
                transaction.set_rollback(True)

        self.stdout.write("")
        summary = f"created={created}  updated={updated}  deleted={deleted}  skipped={skipped}"
        if dry_run:
            self.stdout.write(
                self.style.WARNING(f"Dry run — no changes saved.  {summary}")
            )
        else:
            self.stdout.write(self.style.SUCCESS(f"Done.  {summary}"))
            self._report_failures()

    @staticmethod
    def _description_language_fields(
        result: DescriptionResult | None, event: Event | None, description: str
    ) -> dict:
        """Language fields to write for a record, given its pre-pass result.

        Without a result (translation off or skipped), an existing event whose
        description changed gets its now-stale fields reset, so the English
        page never shows a translation of an old text and backfill_translations
        picks the event up again; otherwise the fields are left as they are.
        """
        if result is not None:
            return result.as_fields()
        if event is not None and event.description != description:
            return DescriptionResult().as_fields()
        return {}

    def _match_rescheduled(self, existing, incoming, moved_index) -> dict:
        """Pair new dates with the existing events they replace.

        Events are keyed by source URL and start, so a changed start (a venue
        moving a show, or giving a time where only the date was known) reads
        as one date gone and another added. Within one show (same source URL
        and title), a gone and a new date are paired when they are the only
        ones on their day, then when they are the only ones left at all;
        anything less clear stays a deletion and a creation. Returns
        {incoming key: existing key}.
        """
        now = timezone.now()
        today = timezone.localdate(now)

        def show(key, title):
            return key[0], str(title).strip().casefold()

        def day(key):
            return timezone.localtime(key[1]).date()

        new_dates: dict[tuple, list] = defaultdict(list)
        moved_from = set()
        for key, rec in incoming.items():
            if key in existing or day(key) < today:
                continue
            moved = self._moved_event(rec, key[1], moved_index, incoming, set())
            if moved is not None:
                moved_from.add((str(moved.source_url), key[1]))
            else:
                new_dates[show(key, rec.get("title", ""))].append(key)

        gone_dates: dict[tuple, list] = defaultdict(list)
        for key, event in existing.items():
            if key in incoming or key in moved_from:
                continue
            # Past dates drop out of a listing by themselves; only today's
            # untimed one (00:00) can still be waiting for its time.
            untimed_today = (
                day(key) == today
                and timezone.localtime(key[1]).time() == datetime.time.min
            )
            if key[1] >= now or untimed_today:
                gone_dates[show(key, event.title)].append(key)

        pairs = {}
        for name, new in new_dates.items():
            gone = gone_dates.get(name, [])
            for new_key in list(new):
                same_day_gone = [k for k in gone if day(k) == day(new_key)]
                same_day_new = [k for k in new if day(k) == day(new_key)]
                if len(same_day_gone) == 1 and len(same_day_new) == 1:
                    pairs[new_key] = same_day_gone[0]
                    gone.remove(same_day_gone[0])
                    new.remove(new_key)
            if len(gone) == 1 and len(new) == 1:
                pairs[new[0]] = gone[0]
        return pairs

    def _moved_event(
        self,
        rec: dict,
        start_dt_utc: datetime.datetime,
        moved_index: dict[tuple[str, datetime.datetime, str], Event],
        incoming: dict[tuple[str, datetime.datetime], dict],
        rematched: set[tuple[str, datetime.datetime]],
    ) -> Event | None:
        """Return the existing event this record describes under a new URL.

        Only an event the incoming set no longer accounts for under its own
        source_url can have moved, so an existing event that still has a record
        of its own is never a candidate.
        """
        event = moved_index.get(
            (
                rec.get("title", ""),
                start_dt_utc,
                rec.get("venue_name", self.default_venue_name),
            )
        )
        if event is None:
            return None
        old_key = (str(event.source_url), start_dt_utc)
        if old_key in incoming or old_key in rematched:
            return None
        return event

    def _claim_moved_event(
        self,
        rec: dict,
        start_dt_utc: datetime.datetime,
        moved_index: dict[tuple[str, datetime.datetime, str], Event],
        incoming: dict[tuple[str, datetime.datetime], dict],
        rematched: set[tuple[str, datetime.datetime]],
    ) -> Event | None:
        """Like ``_moved_event``, but marks the match as taken.

        Claiming keeps the event out of stale deletion and stops a second
        record with the same title, start and venue from adopting it too.
        """
        event = self._moved_event(rec, start_dt_utc, moved_index, incoming, rematched)
        if event is not None:
            rematched.add((str(event.source_url), start_dt_utc))
        return event

    def _stale_deletion_is_safe(
        self,
        existing: dict[tuple[str, datetime.datetime], Event],
        incoming: dict[tuple[str, datetime.datetime], dict],
        force_delete: bool,
    ) -> bool:
        """Guard against wiping a source's events on partial scraper failure.

        Compares *future* event counts only — past events naturally age out of
        the incoming set and shouldn't count against the scraper. Returns
        False (skip deletion, report to Sentry) when the incoming future
        count looks implausibly low vs. what's already in the DB.
        """
        if force_delete:
            return True

        now = timezone.now()
        existing_future_count = sum(
            1
            for key in existing
            if key[1] >= now  # key[1] is start_dt_utc
        )
        if existing_future_count < STALE_DELETION_GUARD_MIN_EXISTING:
            return True

        incoming_future_count = sum(1 for key in incoming if key[1] >= now)
        min_required = math.ceil(STALE_DELETION_MIN_RATIO * existing_future_count)

        if incoming_future_count < min_required:
            message = (
                f"Stale-deletion guard tripped for '{self.external_source}': "
                f"only {incoming_future_count} future events scraped vs. "
                f"{existing_future_count} existing in DB (need >= {min_required}). "
                "Skipping deletion; use --force-delete to override."
            )
            self.stderr.write(self.style.ERROR(f"  {message}"))
            with sentry_sdk.new_scope() as scope:
                scope.set_tag("scraper", self.external_source)
                sentry_sdk.capture_message(message, level="warning")
            return False

        return True

    def _resolve_image_storage_name(self, image_url: str) -> str | None:
        """Download, validate, and upload *image_url*; return its storage name.

        Pure I/O — no DB writes here, deliberately: this is called *before* the
        per-event DB transaction opens so a slow/stalled image download (up to
        20s) or storage upload doesn't hold a Postgres transaction open. Images
        are stored with content-addressed filenames (events/img_<sha256>.webp)
        so that multiple events importing the same source image share one file
        in storage rather than storing independent copies. Returns None if no
        image could be obtained; failures are logged, never raised.
        """
        # SSRF mitigation: only download from explicitly allowed domains.
        if self.allowed_image_domains:
            from urllib.parse import urlparse

            host = urlparse(image_url).hostname or ""
            if not any(
                host == d or host.endswith("." + d) for d in self.allowed_image_domains
            ):
                self.stderr.write(
                    f"    Blocked image from non-allowlisted domain '{host}': {image_url}"
                )
                return None
        else:
            self.stderr.write(
                f"    No allowed_image_domains set for {self.external_source}; skipping image"
            )
            return None

        result = _download_image(image_url, self.allowed_image_domains)
        if result is None:
            self.stderr.write(f"    Could not download image: {image_url}")
            return None

        _filename, data = result
        try:
            from django.core.files.base import ContentFile
            from django.core.files.storage import default_storage

            from events.images import validate_and_process

            processed = validate_and_process(io.BytesIO(data))
            content_bytes = processed.read()
            hash_hex = hashlib.sha256(content_bytes).hexdigest()
            storage_name = f"events/img_{hash_hex}.webp"

            if default_storage.exists(storage_name):
                return storage_name
            return default_storage.save(
                storage_name, ContentFile(content_bytes, name=storage_name)
            )
        except Exception as exc:
            self.stderr.write(f"    Image processing failed for {image_url}: {exc}")
            return None
