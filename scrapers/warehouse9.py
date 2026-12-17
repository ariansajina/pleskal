"""Scraper for https://warehouse9.dk/calendar/

Warehouse9 runs WordPress with The Events Calendar (Tribe Events) plugin,
whose REST API (``/wp-json/tribe/events/v1/events``) lists events as JSON:
titles, dates, an HTML description, venue, cost, source URLs (per date for a
recurring event) and a poster image, a page of up to 50 events per request.
The plugin's iCal feed carries the same data but sits behind a Cloudflare bot
challenge that refuses the scraper; the REST API doesn't.

Warehouse9 events are marked wheelchair accessible: the venue has a level
entrance and a gender-neutral accessible toilet (stated in an "Access
Information" note that every event's description carries). An event the API
places somewhere other than Warehouse9, and whose description lacks the note or
denies access, isn't claimed.

Usage:
    uv run python scrapers/warehouse9.py
    uv run python scrapers/warehouse9.py --output events.json
    uv run python scrapers/warehouse9.py --dry-run   # print JSON, don't write
"""

from __future__ import annotations

import datetime
import html
import logging
import re
import zoneinfo

import markdownify
import requests

from events.limits import MAX_VENUE_LENGTH
from scrapers.accessibility import wheelchair_access_from_text
from scrapers.base import HEADERS, build_arg_parser, make_session, write_output

BASE_URL = "https://warehouse9.dk"
CALENDAR_URL = f"{BASE_URL}/calendar/"  # the human listing (scraper-health)
API_URL = f"{BASE_URL}/wp-json/tribe/events/v1/events"
PER_PAGE = 50
# The API's start_date filter keeps events that *start* on or after it, so it
# looks back far enough to keep a residency that's already running (they last
# about two weeks); is_upcoming() then drops what has ended.
LOOKBACK_DAYS = 90
# Safety cap on followed next_rest_url links (a few pages in practice).
MAX_PAGES = 20
EXTERNAL_SOURCE = "warehouse9"
VENUE_NAME = "Warehouse9"
CPH_TZ = zoneinfo.ZoneInfo("Europe/Copenhagen")

# Title/description keyword → pleskal EventCategory.  The API carries no
# per-event category, so we infer one from the text and otherwise default to
# "performance" (Warehouse9 is a performance-art venue).  Order matters: the
# first matching keyword wins.
_CATEGORY_KEYWORDS: list[tuple[str, str]] = [
    ("work presentation", "worksharing"),
    ("work-in-progress", "worksharing"),
    ("work in progress", "worksharing"),
    ("work sharing", "worksharing"),
    ("worksharing", "worksharing"),
    # A showing as a noun, not "showing each other respect".
    ("showing:", "worksharing"),
    ("open showing", "worksharing"),
    ("public showing", "worksharing"),
    ("work showing", "worksharing"),
    ("studio showing", "worksharing"),
    # Before "workshop": an open stage's description mentions its workshops.
    ("open stage", "performance"),
    ("workshop", "workshop"),
    ("artist talk", "talk"),
    ("talk", "talk"),
    ("open practice", "openpractice"),
    ("open studio", "openpractice"),
    ("open call", "other"),
    # A residency's title says so ("Qlab artistic development"); after the
    # public formats, since workshop copy often mentions the host residency.
    ("residency", "other"),
    ("artistic development", "other"),
    ("party", "social"),
    ("celebration", "social"),
]

# Free admission: "The workshops are free", "Entrance: Free".  Not "level
# free entrance" / "step-free" (access), nor "please feel free to choose".
_FREE_RE = re.compile(
    r"(?<!feel )(?<!level )(?<!step-)(?<!step )(?<!barrier-)\bfree\b(?!\s+to\b)"
    r"|\bgratis\b|\bno charge\b",
    re.IGNORECASE,
)
# Every event ends with the same access note ("Warehouse9 has level free
# entrance to the space ..."), which says nothing about the price.
_ACCESS_SECTION_RE = re.compile(r"\baccess(?:ibility)? information\b", re.IGNORECASE)

log = logging.getLogger(__name__)


# ── API fetch ─────────────────────────────────────────────────────────────────


class APIUnavailable(RuntimeError):
    """The REST API refused the request or answered without JSON.

    Raised in place of a bare HTTPError / JSONDecodeError so the failure report
    says what came back: a Cloudflare challenge (``cf-mitigated``) means the
    scraper's host is blocked, as the plugin's iCal feed already is.
    """


def _api_json(resp: requests.Response) -> dict:
    """Return the JSON body of an API answer, or raise :class:`APIUnavailable`."""
    content_type = resp.headers.get("Content-Type", "")
    challenge = resp.headers.get("cf-mitigated", "")
    if not resp.ok or "json" not in content_type.lower():
        raise APIUnavailable(
            f"Warehouse9 REST API unavailable: HTTP {resp.status_code}"
            f" ({content_type or 'no Content-Type'}"
            + (f", Cloudflare {challenge}" if challenge else "")
            + f") from {resp.url}: {resp.text[:200]!r}"
        )
    try:
        data = resp.json()
    except ValueError as exc:
        raise APIUnavailable(
            f"Warehouse9 REST API answered invalid JSON from {resp.url}:"
            f" {resp.text[:200]!r}"
        ) from exc
    if not isinstance(data, dict):
        raise APIUnavailable(f"Warehouse9 REST API answered {type(data).__name__}")
    return data


def fetch_events(
    session: requests.Session | None = None,
    today: datetime.date | None = None,
) -> list[dict]:
    """Fetch every listed event from the REST API, following its pagination."""
    session = session or make_session()
    today = today or datetime.datetime.now(CPH_TZ).date()
    since = today - datetime.timedelta(days=LOOKBACK_DAYS)
    url: str | None = API_URL
    params: dict | None = {"per_page": PER_PAGE, "start_date": since.isoformat()}
    events: list[dict] = []
    for _ in range(MAX_PAGES):
        if not url:
            break
        resp = session.get(url, params=params, headers=HEADERS, timeout=30)
        data = _api_json(resp)
        events.extend(data.get("events") or [])
        # next_rest_url carries every query parameter itself.
        url, params = data.get("next_rest_url"), None
    else:
        if url:
            log.warning("Stopped after %d pages of %s", MAX_PAGES, API_URL)
    return events


# ── Field extraction ──────────────────────────────────────────────────────────

_UTC_TIMEZONES = {"UTC", "UTC+0", "UTC+00:00", "Etc/UTC"}


def _parse_api_datetime(value: str) -> datetime.datetime | None:
    """Parse the API's local "YYYY-MM-DD HH:MM:SS" into a naive datetime."""
    try:
        return datetime.datetime.fromisoformat((value or "").strip())
    except ValueError:
        return None


def _to_utc(
    value: datetime.datetime | datetime.date, timezone: str = ""
) -> datetime.datetime:
    """Normalise an API wall-clock date/time to an aware UTC datetime.

    The API gives each event's times on the wall clock of its ``timezone``,
    but that is an editor's per-event setting and not always right: the
    Qspace series is saved as Europe/London while the site shows (and the
    copy says) the Copenhagen wall-clock time, "18:30–20:30".  Every event is
    in Copenhagen, so a time is read as Copenhagen wall-clock time; only an
    explicit UTC time is converted.  Bare dates (all-day events) are
    interpreted as midnight Copenhagen time.
    """
    if isinstance(value, datetime.datetime):
        tz = datetime.UTC if timezone in _UTC_TIMEZONES else CPH_TZ
        return value.replace(tzinfo=tz).astimezone(datetime.UTC)
    # datetime.date (all-day) → midnight CPH
    return datetime.datetime(
        value.year, value.month, value.day, tzinfo=CPH_TZ
    ).astimezone(datetime.UTC)


def _event_times(
    event: dict,
) -> tuple[datetime.datetime | None, datetime.datetime | None]:
    """Return an API event's (start, end) in UTC; either may be None.

    An all-day event runs from midnight Copenhagen on its first day to the
    midnight after its last day (the API ends it at 23:59:59).
    """
    start = _parse_api_datetime(event.get("start_date") or "")
    end = _parse_api_datetime(event.get("end_date") or "")
    if event.get("all_day"):
        start_dt = _to_utc(start.date()) if start else None
        end_dt = _to_utc(end.date() + datetime.timedelta(days=1)) if end else None
        return start_dt, end_dt
    timezone = event.get("timezone") or ""
    return (
        _to_utc(start, timezone) if start else None,
        _to_utc(end, timezone) if end else None,
    )


_LONE_BR_RE = re.compile(
    r"<(b|strong|em|i|span)\b[^>]*>\s*<br\s*/?>\s*</\1>", re.IGNORECASE
)


def _format_description(raw_html: str) -> str:
    """Convert the API's HTML description to markdown.

    The editor wraps text in styled ``<span>``s and puts ``<br>`` inside bold
    headings; whitespace-only lines are dropped and runs of blank lines
    collapsed so paragraphs stay separated by exactly one blank line. A
    ``<br>`` stays a hard line break (two trailing spaces).
    """
    # A line break alone in an inline tag ("<b>WHERE</b><b><br /></b>Warehouse9")
    # is dropped with the empty tag; move it out so the lines stay apart.
    raw_html = _LONE_BR_RE.sub("<br />", raw_html or "")
    text = markdownify.markdownify(raw_html, heading_style="ATX")
    text = text.replace("\xa0", " ")
    paragraphs: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        if line.strip():
            # Keep markdownify's two-space hard line break (from <br>).
            current.append(line.strip() + ("  " if line.endswith("  ") else ""))
        elif current:
            paragraphs.append("\n".join(current).rstrip())
            current = []
    if current:
        paragraphs.append("\n".join(current).rstrip())
    return "\n\n".join(paragraphs).strip()


def _split_location(location: str) -> tuple[str, str]:
    """Split a location string into (venue_name, venue_address).

    The location reads "Warehouse9, <street>, <city>, ..." (the API venue's
    name and address joined, see _venue_location).  We take
    the first comma-separated part as the venue name and the second as the
    street address; any trailing city/postcode/country parts are dropped so
    the address stays a bare street, matching the other scrapers' convention
    (Event._build_geocode_query appends ", Copenhagen, Denmark" itself).
    """
    location = (location or "").strip()
    if not location:
        return VENUE_NAME, ""
    parts = [p.strip() for p in location.split(",")]
    venue_name = parts[0] or VENUE_NAME
    venue_address = parts[1].strip() if len(parts) > 1 else ""
    return venue_name[:MAX_VENUE_LENGTH], venue_address[:MAX_VENUE_LENGTH]


def _determine_category(title: str, description: str) -> str:
    """Infer a pleskal category from the event text, defaulting to performance.

    The title is the authoritative signal, so it is matched first; a stray
    keyword in the body (e.g. "workshop" mentioned in a party description) must
    not override a clear title like "Summer Party".
    """
    for haystack in (title.lower(), description.lower()):
        for keyword, category in _CATEGORY_KEYWORDS:
            if keyword in haystack:
                return category
    return "performance"


def _is_free(title: str, description: str) -> bool:
    """Return True if the event text signals free admission."""
    description = _ACCESS_SECTION_RE.split(description, maxsplit=1)[0]
    return bool(_FREE_RE.search(f"{title}\n{description}"))


def _extract_image_url(event: dict) -> str:
    """Return the event's poster image URL, or '' (the API sends False)."""
    image = event.get("image")
    if isinstance(image, dict):
        return str(image.get("url") or "").strip()
    return ""


def _venue_location(event: dict) -> str:
    """Join the API venue's name and address ('' without a venue).

    The API sends ``venue`` as an object, or as an empty list when the event
    has none (then it is Warehouse9 itself, see _split_location).
    """
    venue = event.get("venue")
    if not isinstance(venue, dict):
        return ""
    name = html.unescape(str(venue.get("venue") or "")).strip()
    address = html.unescape(str(venue.get("address") or "")).strip()
    return ", ".join(part for part in (name or VENUE_NAME, address) if part)


def _price(event: dict) -> tuple[bool, str]:
    """Return (cost says free, price note) from the API's ``cost`` field."""
    cost = html.unescape(str(event.get("cost") or "")).strip()
    if not cost:
        return False, ""
    if cost == "0" or _FREE_RE.search(cost):
        return True, ""
    return False, cost[:200]


def build_record(event: dict) -> dict | None:
    """Map a single REST API event to a pleskal event record dict.

    Returns None when essential fields (title, start, URL) are missing.
    """
    title = " ".join(html.unescape(str(event.get("title") or "")).split())
    if not title:
        return None

    start_dt, end_dt = _event_times(event)
    if start_dt is None:
        log.warning("Skipping event with no start date: %s", title)
        return None

    source_url = str(event.get("url") or "").strip()
    if not source_url:
        log.warning("Skipping event with no URL: %s", title)
        return None

    description = _format_description(str(event.get("description") or ""))
    venue_name, venue_address = _split_location(_venue_location(event))
    cost_is_free, price_note = _price(event)

    return {
        "title": title,
        "description": description,
        "start_datetime": start_dt.isoformat(),
        "end_datetime": end_dt.isoformat() if end_dt else None,
        "venue_name": venue_name,
        "venue_address": venue_address,
        "category": _determine_category(title, description),
        "is_free": cost_is_free or _is_free(title, description),
        "is_wheelchair_accessible": _is_wheelchair_accessible(description, venue_name),
        "price_note": price_note,
        "source_url": source_url,
        "external_source": EXTERNAL_SOURCE,
        "image_url": _extract_image_url(event),
    }


def _is_wheelchair_accessible(description: str, venue_name: str) -> bool:
    """Whether the event is accessible: the note in its description, else the venue.

    The note ("level free entrance ... accessible toilet ... via a certified
    stairlift") describes Warehouse9's own space, so an event held elsewhere
    counts only if its description carries it too. An event without a venue
    is at Warehouse9 (see _split_location).
    """
    stated = wheelchair_access_from_text(description)
    if stated is not None:
        return stated
    return venue_name.lower() == VENUE_NAME.lower()


def is_upcoming(record: dict, now: datetime.datetime | None = None) -> bool:
    """Return True if the event ends today or in the future."""
    if now is None:
        now = datetime.datetime.now(datetime.UTC)
    ref = record.get("end_datetime") or record["start_datetime"]
    try:
        ref_dt: datetime.datetime = datetime.datetime.fromisoformat(ref)
    except ValueError:
        return False
    return ref_dt >= now


# ── Main scrape entry point ───────────────────────────────────────────────────


def scrape() -> list[dict]:
    """Fetch the REST API, build records, and filter to upcoming events."""
    records: list[dict] = []
    for event in fetch_events():
        record = build_record(event)
        if record is not None:
            records.append(record)

    log.info("Parsed %d event records from the API", len(records))

    now = datetime.datetime.now(datetime.UTC)
    upcoming = [r for r in records if is_upcoming(r, now)]
    log.info("%d upcoming events after date filter", len(upcoming))

    return upcoming


def main() -> None:
    args = build_arg_parser(
        "Scrape warehouse9.dk calendar (Tribe Events REST API)",
        "warehouse9_events.json",
        include_delay=False,
    ).parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    records = scrape()
    write_output(records, args.output, args.dry_run)


if __name__ == "__main__":
    main()
