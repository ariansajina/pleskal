import datetime
import logging
import re
import secrets
import uuid
from typing import cast

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import models
from django.templatetags.static import static
from django.utils import timezone

from config.slugs import danish_slugify

from .limits import (
    MAX_PRICE_NOTE_LENGTH,
    MAX_SLUG_LENGTH,
    MAX_SOURCE_URL_LENGTH,
    MAX_TITLE_LENGTH,
    MAX_VENUE_LENGTH,
)
from .validators import validate_url_scheme

logger = logging.getLogger(__name__)

# Assumed length of an event with no end time, for consumers that need one
# (feeds, calendar links, structured data). Retention still counts from start.
DEFAULT_EVENT_DURATION = datetime.timedelta(hours=1)
# An event ending the next day up to this time is a night out ("22:00 – 02:00"),
# shown without its end date; any later end is shown with it.
OVERNIGHT_END = datetime.time(6)

# Field length constraints are defined in events.limits (Django-free, so
# scrapers can use them standalone); need to makemigrations if they change.

# Default images shown when an event has no scraped/uploaded image of its own.
# Keyed by Event.external_source; static paths under static/images/defaults/.
# Sources without an entry and user-created events (blank external_source)
# fall back to DEFAULT_EVENT_IMAGE.
DEFAULT_PUBLISHER_IMAGES = {
    "dansehallerne": "images/defaults/dansehallerne.webp",
    "hautscene": "images/defaults/hautscene.webp",
    "kbhdanser": "images/defaults/kbhdanser.webp",
    "sort-hvid": "images/defaults/sort-hvid.webp",
    "sydhavnteater": "images/defaults/sydhavnteater.webp",
    "toastercph": "images/defaults/toastercph.webp",
    "warehouse9": "images/defaults/warehouse9.webp",
}
DEFAULT_EVENT_IMAGE = "images/logo.png"
# List-card sizes of the defaults above (see events.images.make_thumbnail),
# at the same path under a thumbs/ directory. Regenerate them when a default
# image changes; test_static_manifest checks they exist.
DEFAULT_THUMBNAIL_DIR = "thumbs"


def default_thumbnail_path(path: str) -> str:
    """Static path of the list-card thumbnail of default image *path*."""
    directory, _, filename = path.rpartition("/")
    return f"{directory}/{DEFAULT_THUMBNAIL_DIR}/{filename}"


def _ended_before(now, days) -> models.Q:
    """Events that ended more than *days* before *now*.

    An event with no end time counts as ending when it starts, so a
    long-running event is never treated as over while it is still on.
    """
    cutoff = now - timezone.timedelta(days=days)
    return models.Q(end_datetime__lt=cutoff) | models.Q(
        end_datetime__isnull=True, start_datetime__lt=cutoff
    )


_SCRAPED = ~models.Q(external_source="")


def expired_events_q(now=None) -> models.Q:
    """Scraped events past SCRAPED_EVENT_RETENTION_DAYS, due for deletion.

    Only scraped events (non-blank external_source) ever expire;
    user-published events are never deleted.
    """
    now = now or timezone.now()
    return _SCRAPED & _ended_before(now, settings.SCRAPED_EVENT_RETENTION_DAYS)


def hidden_events_q(now=None) -> models.Q:
    """Past events too old to show in the event list.

    Expired scraped events (hidden before the daily purge gets to them) and
    user-published events that ended more than USER_EVENT_HIDE_AFTER_DAYS ago.
    """
    now = now or timezone.now()
    return expired_events_q(now) | (
        ~_SCRAPED & _ended_before(now, settings.USER_EVENT_HIDE_AFTER_DAYS)
    )


def _untimed_today(now) -> models.Q:
    """Events dated today with no time known (a scraper's 00:00 placeholder,
    without an end): on until the day is over, not over since midnight."""
    midnight = timezone.localtime(now).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return models.Q(start_datetime=midnight, end_datetime__isnull=True)


def current_events_q(now=None) -> models.Q:
    """Upcoming events and ones still running: what listings call upcoming.

    An event with no end time counts as over once it starts, except an
    untimed one (see _untimed_today). Exact complement of past_events_q.
    """
    now = now or timezone.now()
    return (
        models.Q(start_datetime__gte=now)
        | models.Q(end_datetime__gt=now)
        | _untimed_today(now)
    )


def past_events_q(now=None) -> models.Q:
    """Events that are over; exact complement of current_events_q."""
    now = now or timezone.now()
    return models.Q(start_datetime__lt=now) & (
        models.Q(end_datetime__lte=now)
        | (models.Q(end_datetime__isnull=True) & ~_untimed_today(now))
    )


class EventCategory(models.TextChoices):
    PERFORMANCE = "performance", "Performance"
    WORKSHARING = "worksharing", "Worksharing"
    WORKSHOP = "workshop", "Workshop"
    OPENPRACTICE = "openpractice", "Open Practice"
    TALK = "talk", "Talk"
    SOCIAL = "social", "Social"
    OTHER = "other", "Other"


class DescriptionLanguage(models.TextChoices):
    DANISH = "da", "Danish"
    ENGLISH = "en", "English"
    MIXED = "mixed", "Danish and English"


def _name_words(name: str) -> list[str]:
    """The words of a venue or publisher name, case-folded, for comparing."""
    return re.findall(r"\w+", name.casefold())


class EventSeries(models.Model):
    """Several dates of one event: its occurrences are ordinary Event rows
    linking here, shown as one card in listings.

    A recurring event stores what repeats (`rrule`, an RFC 5545 RRULE without
    COUNT/UNTIL, as written by events.recurrence.Pattern) and from when
    (`dtstart`, which fixes the phase of e.g. "every 2 weeks"). Where it ends
    isn't stored: the series ends at its last occurrence, so the owner can
    extend or shorten it (events/series.py).

    A scraped show with several dates has no rule (blank `rrule`): its dates
    are whatever the source lists. `source_key` identifies it across imports
    (see events.series.scraped_series_key). Either kind is deleted with its
    last occurrence (events/signals.py).
    """

    objects = models.Manager()
    DoesNotExist: type[ObjectDoesNotExist]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    rrule = models.CharField(max_length=200, blank=True)
    dtstart = models.DateTimeField()
    source_key = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name_plural = "event series"
        constraints = [
            models.UniqueConstraint(
                fields=["source_key"],
                condition=~models.Q(source_key=""),
                name="unique_event_series_source_key",
            )
        ]

    def __str__(self):
        if not self.rrule:
            return str(self.source_key) or f"dates from {self.dtstart:%Y-%m-%d}"
        return f"{self.rrule} from {self.dtstart:%Y-%m-%d}"

    @property
    def pattern(self):
        """The repeat rule, or None for a series of listed dates (scraped)."""
        from .recurrence import Pattern

        if not self.rrule:
            return None
        return Pattern.from_rrule(str(self.rrule))


# Fixed paths routed under /events/ (events/urls.py) that an event slug must
# never take.
RESERVED_EVENT_SLUGS = frozenset({"submit"})


class Event(models.Model):
    objects = models.Manager()
    DoesNotExist: type[ObjectDoesNotExist]
    series_id: uuid.UUID | None

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    slug = models.SlugField(max_length=MAX_SLUG_LENGTH, unique=True, editable=False)
    title = models.CharField(max_length=MAX_TITLE_LENGTH)
    description = models.TextField(blank=True, max_length=4000)
    image = models.ImageField(
        upload_to="events/",
        blank=True,
        null=True,
    )
    # List-card rendition of `image`, kept in sync by save() (see
    # _sync_thumbnail); content-addressed, so events sharing an image share it.
    thumbnail = models.ImageField(
        upload_to="events/thumbs/",
        blank=True,
        null=True,
        editable=False,
    )
    # Scraped events only: the source URL `image` was downloaded from, so the
    # importer can tell when the venue swaps the image (e.g. replaces an
    # "image coming soon" placeholder) and re-download it.
    image_source_url = models.URLField(max_length=2000, blank=True, editable=False)
    start_datetime = models.DateTimeField()
    end_datetime = models.DateTimeField(blank=True, null=True)
    venue_name = models.CharField(max_length=MAX_VENUE_LENGTH)
    venue_address = models.CharField(max_length=MAX_VENUE_LENGTH, blank=True)
    category = models.CharField(
        max_length=20,
        choices=EventCategory.choices,
        default=EventCategory.OTHER,
    )
    is_free = models.BooleanField(default=False)
    is_wheelchair_accessible = models.BooleanField(default=False)
    price_note = models.CharField(max_length=MAX_PRICE_NOTE_LENGTH, blank=True)
    source_url = models.URLField(
        max_length=MAX_SOURCE_URL_LENGTH,
        blank=True,
        validators=[validate_url_scheme],
    )
    external_source = models.CharField(max_length=100, blank=True)
    # Scraped events only: the iCal UID to keep using after the importer changed
    # what it is otherwise derived from (source URL, start time); blank until
    # then. See events.feeds.stable_uid.
    ical_uid = models.CharField(
        max_length=100, blank=True, default="", db_default="", editable=False
    )
    latitude = models.FloatField(blank=True, null=True)
    longitude = models.FloatField(blank=True, null=True)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="events",
    )
    is_draft = models.BooleanField(default=False)
    # Set on the occurrences of a recurring event (see EventSeries).
    series = models.ForeignKey(
        EventSeries,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="occurrences",
        editable=False,
    )
    # Language processing of scraped descriptions (events/translation.py).
    # `description` always keeps the scraped original; these fields hold the
    # per-language versions derived from it, so a bilingual site can later
    # serve either language via description_for().
    description_language = models.CharField(
        max_length=5,
        choices=DescriptionLanguage.choices,
        blank=True,
        help_text="Language of the original description; blank = not processed.",
    )
    description_da = models.TextField(
        blank=True,
        help_text="Danish part of a mixed-language description.",
    )
    description_en = models.TextField(
        blank=True,
        help_text=(
            "English version: machine translation of a Danish description, "
            "or the English part of a mixed-language one."
        ),
    )
    description_en_is_machine = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start_datetime", "id"]
        constraints = [
            # Dedupes the same event arriving twice (two scrapers, or a
            # scraper and a manual submission). The venue is part of the key
            # so that generic titles ("Open Practice") at the same time in
            # different venues don't collide.
            models.UniqueConstraint(
                fields=["title", "start_datetime", "venue_name"],
                name="unique_event_title_start_datetime_venue",
            )
        ]
        indexes = [
            # Every public listing query filters is_draft + start_datetime and
            # sorts by start_datetime (event list, map, feeds).
            models.Index(fields=["is_draft", "start_datetime"]),
        ]

    # Storage name of `image` as last loaded from / saved to the database, so
    # save() can tell when it changed. None when unknown (image deferred).
    _saved_image_name: str | None = None

    def __str__(self):
        return self.title

    @classmethod
    def from_db(cls, db, field_names, values, *, fetch_mode=None):
        instance = super().from_db(db, field_names, values, fetch_mode=fetch_mode)
        if "image" in field_names:
            instance._saved_image_name = instance.image.name or ""
        return instance

    def get_absolute_url(self):
        from django.urls import reverse

        return reverse("event_detail", kwargs={"slug": self.slug})

    def _generate_unique_slug(self):
        """Generate a unique slug from the title, appending a suffix on collision."""
        # Reserve room for "-<4 hex chars>" so a colliding slug never exceeds
        # the slug column's max_length.
        suffix_room = 5
        base_slug = danish_slugify(self.title)[: MAX_SLUG_LENGTH - suffix_room]
        if not base_slug:
            base_slug = "event"
        slug = base_slug
        # A slug equal to a fixed path under /events/ ("submit") would be
        # shadowed by that route, leaving the event's detail page unreachable.
        while slug in RESERVED_EVENT_SLUGS or Event.objects.filter(slug=slug).exists():
            suffix = secrets.token_hex(2)
            slug = f"{base_slug}-{suffix}"
        return slug

    def clean(self):
        errors = {}

        # Title length
        if self.title and len(str(self.title)) < 3:
            errors["title"] = "Title must be at least 3 characters."

        # Start datetime must be in the future (only on creation)
        if self._state.adding and self.start_datetime:
            if self.start_datetime <= timezone.now():
                errors["start_datetime"] = "Start date and time must be in the future."
            # At most 1 year ahead, except for scraper (system) accounts,
            # which list whatever their source publishes.
            one_year = timezone.now() + timezone.timedelta(days=365)
            if self.start_datetime > one_year and not self._submitted_by_system():
                errors["start_datetime"] = (
                    "Start date must not be more than 1 year in the future."
                )

        # End datetime must be after start datetime
        if (
            self.end_datetime
            and self.start_datetime
            and self.end_datetime <= self.start_datetime
        ):
            errors["end_datetime"] = (
                "End date and time must be after start date and time."
            )

        if errors:
            raise ValidationError(errors)

    def _submitted_by_system(self) -> bool:
        """True for events published by a scraper (system) account."""
        submitter = self.submitted_by
        return bool(submitter and submitter.is_system_account)  # ty: ignore[missing-attribute]

    @property
    def publisher_is_venue(self) -> bool:
        """True when the publisher's name is the venue's, give or take a word
        ("HAUT" at "HAUT scene", "FÅR302" at "Teater FÅR302"): the list card
        then leaves out its "by" line, which would repeat the venue."""
        submitter = self.submitted_by
        if not submitter or not submitter.display_name:  # ty: ignore[missing-attribute]
            return False
        publisher = _name_words(submitter.display_name)  # ty: ignore[missing-attribute]
        venue = _name_words(str(self.venue_name))
        short, long = sorted((publisher, venue), key=len)
        return bool(short) and any(
            long[i : i + len(short)] == short for i in range(len(long) - len(short) + 1)
        )

    @property
    def has_map_location(self) -> bool:
        """True when the venue has been successfully geocoded to lat/lon."""
        return self.latitude is not None and self.longitude is not None

    @property
    def effective_end(self) -> datetime.datetime:
        """end_datetime, or start_datetime + DEFAULT_EVENT_DURATION when unset."""
        if self.end_datetime:
            return cast(datetime.datetime, self.end_datetime)
        return cast(datetime.datetime, self.start_datetime) + DEFAULT_EVENT_DURATION

    @property
    def ends_on_later_day(self) -> bool:
        """Whether the end is worth its own date in the listings: it falls on
        a later local day, other than early the next morning."""
        if not self.end_datetime:
            return False
        start = timezone.localtime(self.start_datetime)
        end = timezone.localtime(self.end_datetime)
        if end.date() <= start.date():
            return False
        next_day = end.date() == start.date() + datetime.timedelta(days=1)
        return not (next_day and end.time() <= OVERNIGHT_END)

    def is_over(self, now: datetime.datetime | None = None) -> bool:
        """Whether the event is past, by the same rule as past_events_q."""
        now = now or timezone.now()
        start = cast(datetime.datetime, self.start_datetime)
        if start >= now:
            return False
        if self.end_datetime:
            return cast(datetime.datetime, self.end_datetime) <= now
        local_start, local_now = timezone.localtime(start), timezone.localtime(now)
        untimed = local_start.time() == datetime.time.min
        return not (untimed and local_start.date() == local_now.date())

    @property
    def local_start_date(self):
        """start_datetime's date in the local timezone (for day grouping)."""
        return timezone.localtime(self.start_datetime).date()

    @property
    def display_image_url(self) -> str:
        """URL of the event image, with per-publisher / logo fallbacks.

        Returns the event's own image when set, otherwise the publisher
        default for its external_source, otherwise the pleskal logo.
        """
        if self.image:
            return self.image.url  # ty: ignore[missing-attribute]
        return static(self._default_image_path())

    @property
    def display_thumbnail_url(self) -> str:
        """Small rendition of display_image_url for the event list cards.

        Falls back to the full image while its thumbnail hasn't been
        generated yet (see the backfill_thumbnails command).
        """
        if self.thumbnail:
            return self.thumbnail.url  # ty: ignore[missing-attribute]
        if self.image:
            return self.image.url  # ty: ignore[missing-attribute]
        return static(default_thumbnail_path(self._default_image_path()))

    def _default_image_path(self) -> str:
        source = str(self.external_source)
        return DEFAULT_PUBLISHER_IMAGES.get(source, DEFAULT_EVENT_IMAGE)

    def _build_geocode_query(self) -> str:
        """Build the Nominatim query string for this event's venue.

        venue_address/venue_name are expected to be a bare street (no city or
        country); those are appended here. If a scraper's address already
        includes them, appending again would duplicate tokens and confuse
        Nominatim, so skip it in that case.
        """
        base = str(self.venue_address or self.venue_name)
        if "denmark" in base.lower():
            return base
        return f"{base}, Copenhagen, Denmark"

    def description_for(self, lang: str) -> str:
        """Return the description in *lang* ("en" or "da"), as best available.

        Falls back to the original when there's no version in that language
        (an English-only event has no Danish text, and a Danish one whose
        translation failed or hasn't run yet has no English).
        """
        language = self.description_language
        if lang == DescriptionLanguage.ENGLISH and language in (
            DescriptionLanguage.DANISH,
            DescriptionLanguage.MIXED,
        ):
            return str(self.description_en or self.description)
        if lang == DescriptionLanguage.DANISH and language == DescriptionLanguage.MIXED:
            return str(self.description_da or self.description)
        return str(self.description)

    @property
    def is_machine_translated(self) -> bool:
        """True when the English description shown is a machine translation."""
        return (
            self.description_language == DescriptionLanguage.DANISH
            and bool(self.description_en_is_machine)
            and bool(self.description_en)
        )

    @property
    def source_name(self) -> str:
        """Name of the venue/source a scraped event was imported from."""
        submitter = self.submitted_by
        if submitter:
            return str(submitter.public_name)  # ty: ignore[missing-attribute]
        return str(self.external_source)

    def get_display_description(self):
        """Return the English description (the scraped-event notice is rendered
        separately by the detail template)."""
        return self.description_for(DescriptionLanguage.ENGLISH)

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = self._generate_unique_slug()
        self._maybe_geocode_venue()
        update_fields = kwargs.get("update_fields")
        if update_fields is None or "image" in update_fields:
            thumbnail_changed = self._sync_thumbnail()
            if thumbnail_changed and update_fields is not None:
                kwargs["update_fields"] = {*update_fields, "thumbnail"}
        super().save(*args, **kwargs)
        self._saved_image_name = self.image.name or ""

    def _sync_thumbnail(self) -> bool:
        """Point `thumbnail` at a rendition of the current `image`.

        Regenerates when the image changed, or is set without a thumbnail
        (e.g. an earlier attempt failed); clears it when the image is removed.
        Failures are logged and leave the thumbnail empty, so the list falls
        back to the full image — they never block saving the event. Returns
        True when `thumbnail` was changed.
        """
        image = self.image
        if image and not image._committed:  # ty: ignore[missing-attribute]
            # An upload assigned directly (e.g. through the admin) is only
            # written to storage by Model.save(); write it now so it can be
            # read back for the thumbnail. This is what FileField.pre_save
            # would do.
            image.save(image.name, image.file, save=False)  # ty: ignore[missing-attribute]
        image_name = self.image.name or ""
        changed = self._state.adding or (
            self._saved_image_name is not None and image_name != self._saved_image_name
        )
        if not changed and bool(self.thumbnail) == bool(image_name):
            return False
        self.thumbnail = thumbnail_for_image(self.image) if image_name else None  # ty: ignore[invalid-assignment]
        return True

    def _maybe_geocode_venue(self) -> None:
        """Populate latitude/longitude from Nominatim when the address changes.

        Runs on insert (unless coordinates are already set), or on update when
        venue_name/venue_address changed since the row was last saved. Failures are swallowed — geocoding must never
        block saving an event.
        """
        if not getattr(settings, "GEOCODING_ENABLED", True):
            return
        if not self.venue_name:
            return

        needs_geocode = self._state.adding
        if needs_geocode and self.has_map_location:
            # Coordinates supplied up front (e.g. the cloned dates of a series,
            # which share the first date's venue): nothing to look up. Without
            # this, every clone would call Nominatim, and while it is failing
            # each would wait out the timeout inside the creating transaction.
            return
        if not needs_geocode:
            try:
                previous = Event.objects.only("venue_name", "venue_address").get(
                    pk=self.pk
                )
            except Event.DoesNotExist:
                needs_geocode = True
            else:
                needs_geocode = (
                    previous.venue_name != self.venue_name
                    or previous.venue_address != self.venue_address
                )

        if not needs_geocode:
            return

        if not self._state.adding:
            self.latitude = self.longitude = None  # ty: ignore[invalid-assignment]

        from .geocoding import geocode

        try:
            result = geocode(self._build_geocode_query())
        except Exception:  # pragma: no cover - defensive; geocode already swallows
            logger.warning("Geocoding raised for event %s", self.pk, exc_info=True)
            return

        if result is None:
            logger.info(
                "Geocoding returned no result for event %s (%s)",
                self.pk,
                self.venue_name,
            )
            return

        self.latitude, self.longitude = result  # ty: ignore[invalid-assignment]


def thumbnail_for_image(image_file) -> str | None:
    """Storage name of the thumbnail for the stored *image_file*, or None.

    Reuses the thumbnail of another event with the same image (the importer
    shares one image file across a production's performances); otherwise
    generates one. Failures are logged and return None.
    """
    existing = (
        Event.objects.filter(image=image_file.name)
        .exclude(thumbnail="")
        .exclude(thumbnail__isnull=True)
        .values_list("thumbnail", flat=True)
        .first()
    )
    if existing:
        return existing
    from .images import store_thumbnail

    try:
        return store_thumbnail(image_file)
    except Exception:
        logger.warning(
            "Could not generate a thumbnail for %s", image_file.name, exc_info=True
        )
        return None


class FeedHit(models.Model):
    """Daily hit counter for each feed type, used by the weekly digest."""

    ICAL = "ical"
    RSS = "rss"
    FEED_CHOICES = [(ICAL, "iCal"), (RSS, "RSS")]

    objects = models.Manager()

    feed_type = models.CharField(max_length=10, choices=FEED_CHOICES)
    date = models.DateField()
    count = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = [("feed_type", "date")]

    def __str__(self):
        return f"{self.feed_type} {self.date}: {self.count}"

    @classmethod
    def record(cls, feed_type: str) -> None:
        """Atomically increment the hit counter for today (a single upsert)."""
        from django.utils import timezone

        from config.db import increment_counter

        increment_counter(cls, {"feed_type": feed_type, "date": timezone.localdate()})
