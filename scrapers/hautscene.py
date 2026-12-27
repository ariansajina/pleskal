"""Scraper for https://www.hautscene.dk/en/calendar

Fetches all event listing URLs, visits each detail page, and outputs a JSON
array of event dicts ready for ingestion into the pleskal database.

A course of separate sessions (e.g. three seminars between September and
March) can be listed with only its first date showing, its last date kept as a
hidden end date and the session dates named in the description; such a listing
is split into one record per session (see ``split_sessions``), so it isn't
dated on its long-past first session alone.

A residency can list its whole period as the date and its one public moment in
a separate "Worksharing" row (empty when there is none); the record is then
dated on the worksharing, which is when the public can come.

Wheelchair access follows the place: HAUT is in Thoravej 29, whose accessibility
page (thoravej29.dk/da/tilgaengelighed) describes a ramped main entrance, a level
ground floor (black box, studio 0.1), wide lifts to the other floors and
accessible toilets on every floor. An event held anywhere else isn't claimed.

Usage:
    uv run python scrapers/hautscene.py
    uv run python scrapers/hautscene.py --output events.json
    uv run python scrapers/hautscene.py --dry-run   # print JSON, don't write
"""

from __future__ import annotations

import datetime
import logging
import re
import time
import zoneinfo
from urllib.parse import urljoin

import markdownify
import requests
from bs4 import BeautifulSoup, Tag

from events.limits import MAX_PRICE_NOTE_LENGTH, MAX_VENUE_LENGTH
from scrapers.base import (
    build_arg_parser,
    get_crawl_delay,
    get_soup,
    make_session,
    write_output,
)

BASE_URL = "https://www.hautscene.dk"
CALENDAR_URL = f"{BASE_URL}/en/calendar"
CPH_TZ = zoneinfo.ZoneInfo("Europe/Copenhagen")
EXTERNAL_SOURCE = "hautscene"
HOME_BUILDING = "thoravej"

# Map hautscene format strings → pleskal EventCategory values
CATEGORY_MAP = {
    "talk": "talk",
    "talks": "talk",
    "workshop": "workshop",
    "worksharing": "worksharing",
    "residencies": "other",
    "residency": "other",
    "other events": "other",
    "performances": "performance",
    "performance": "performance",
}

log = logging.getLogger(__name__)


# ── Listing page ──────────────────────────────────────────────────────────────


def _next_page_url(scope: BeautifulSoup | Tag, current_url: str) -> str | None:
    """
    Extract the next-page URL from Webflow's pagination controls in *scope*.

    Webflow renders pagination links whose href contains the current page's
    query string with a page counter.  We find any link whose href includes
    a query parameter ending in ``_page=<N>`` and return the one with the
    highest page number that is greater than the current page.

    Each collection list paginates on its own, so the caller passes the
    upcoming-events list: the calendar page also carries the archive's pager,
    and following that re-fetches the same upcoming events once per archive
    page.

    Falls back to None if no such link is found (last page or single page).
    """
    # Determine current page number from the URL we just fetched
    current_page_match = re.search(r"_page=(\d+)", current_url)
    current_page = int(current_page_match.group(1)) if current_page_match else 1

    best: tuple[int, str] | None = None
    for a in scope.find_all("a", href=True):
        href = str(a["href"])
        m = re.search(r"(_page=)(\d+)", href)
        if not m:
            continue
        n = int(m.group(2))
        if n > current_page and (best is None or n > best[0]):
            best = (n, urljoin(BASE_URL, href))

    return best[1] if best else None


def _listing_date_strs(card: Tag) -> tuple[str, str]:
    """
    Extract (start_date_str, end_date_str) from a calendar-event-teaser card.

    The listing page renders dates inside ``div.event-teaser-date``:
      - first non-style child div  → start date  (e.g. "June 18, 2026")
      - ``div.end-date`` (visible) → end date, only present for multi-day events
    """
    date_div = card.select_one("div.event-teaser-date")
    if not date_div:
        return "", ""

    start_date_str = ""
    for child in date_div.children:
        if not isinstance(child, Tag):
            continue
        # Skip the w-embed wrapper that contains a <style> block
        if child.name == "div" and not child.select_one("style"):
            text = child.get_text(strip=True)
            if text:
                start_date_str = text
                break

    end_el = date_div.select_one(".end-date:not(.w-condition-invisible)")
    end_date_str = end_el.get_text(strip=True) if end_el else ""

    return start_date_str, end_date_str


def _listing_hidden_end_str(card: Tag) -> str:
    """Return the end date Webflow hides on the card, or "".

    A course of sessions can carry its last session as the end date while the
    card shows only the first ("September 23, 2026, 10.00-12.00").  Used only
    to bound ``split_sessions``, never as the event's end.
    """
    end_el = card.select_one("div.event-teaser-date .end-date.w-condition-invisible")
    return end_el.get_text(strip=True) if end_el else ""


def collect_event_listing_data(
    session: requests.Session, delay: float = 0.5
) -> list[dict]:
    """
    Return listing metadata for all upcoming events.

    Each dict contains ``url``, ``start_date_str``, ``end_date_str`` and
    ``hidden_end_date_str`` (an end date the card doesn't show).
    Dates are the rendered text from the calendar page (e.g. "June 18, 2026").
    """
    seen: set[str] = set()
    entries: list[dict] = []

    page_url: str | None = CALENDAR_URL
    pages_fetched = 0
    while page_url:
        if pages_fetched > 0:
            time.sleep(delay)
        pages_fetched += 1
        try:
            soup = get_soup(page_url, session)
        except requests.HTTPError as exc:
            log.warning("[%d] HTTP error fetching %s: %s", pages_fetched, page_url, exc)
            break

        # Only collect from the upcoming events section, not .calendar-archive
        upcoming = soup.select_one("div.calendar-container") or soup
        found_on_page = 0

        for card in upcoming.select("div.calendar-event-teaser"):
            # Find the visible event link (skip w-condition-invisible duplicates)
            a = None
            for link in card.select("a[href]"):
                if "w-condition-invisible" not in (link.get("class") or []):
                    href = str(link.get("href", ""))
                    if re.search(r"/en/events/[^/]+$", href):
                        a = link
                        break
            if not a:
                continue

            url = urljoin(BASE_URL, str(a["href"]))
            if url in seen:
                continue
            seen.add(url)

            start_date_str, end_date_str = _listing_date_strs(card)
            entries.append(
                {
                    "url": url,
                    "start_date_str": start_date_str,
                    "end_date_str": end_date_str,
                    "hidden_end_date_str": _listing_hidden_end_str(card),
                }
            )
            found_on_page += 1

        log.debug(
            "[%d] %s: found %d new event URLs", pages_fetched, page_url, found_on_page
        )
        page_url = _next_page_url(upcoming, page_url)

    log.info("Found %d event URLs across %d listing pages", len(entries), pages_fetched)
    return entries


def collect_event_urls(session: requests.Session, delay: float = 0.5) -> list[str]:
    """Return all unique event detail URLs from the calendar listing."""
    return [e["url"] for e in collect_event_listing_data(session, delay)]


# ── Date / time helpers ────────────────────────────────────────────────────────


def parse_date(date_str: str) -> datetime.date | None:
    """
    Parse a date string into a datetime.date. Supported formats:

    - "Month D, YYYY"    (e.g. "June 18, 2026")  ← listing page format
    - DD.M.YY / DD.MM.YY   (e.g. "24.3.26" → 2026-03-24)
    - DD.M.YYYY / DD.MM.YYYY (e.g. "24.3.2026")
    - YYYY-MM-DD            (e.g. "2026-03-24")

    Returns None on failure.
    """
    s = date_str.strip()
    if not s:
        return None
    # "Month D, YYYY" — the format rendered on the HAUT calendar listing page
    try:
        return datetime.datetime.strptime(s, "%B %d, %Y").date()
    except ValueError:
        pass
    # ISO format
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    # DD.MM.YYYY
    m = re.match(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$", s)
    if m:
        try:
            return datetime.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    # DD.MM.YY (2-digit year → 20XX)
    m = re.match(r"^(\d{1,2})\.(\d{1,2})\.(\d{2})$", s)
    if m:
        try:
            return datetime.date(
                2000 + int(m.group(3)), int(m.group(2)), int(m.group(1))
            )
        except ValueError:
            return None
    return None


_TIME_RANGE_SEP_RE = re.compile(r"[-–—]")
# "15:00", "15.00", "10:00 AM", "4 pm", "4:00 p.m."
_TIME_PART_RE = re.compile(
    r"^(\d{1,2})(?:[:.](\d{2}))?\s*(?:([ap])\.?m\.?)?$", re.IGNORECASE
)


def _parse_time_part(part: str) -> datetime.time | None:
    m = _TIME_PART_RE.match(part)
    if not m:
        return None
    hour, minute, meridiem = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if meridiem is None:
        if m.group(2) is None:
            return None  # a bare number isn't a time
    else:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if meridiem.lower() == "p" else 0)
    try:
        return datetime.time(hour, minute)
    except ValueError:
        return None


def parse_time(time_str: str) -> tuple[datetime.time, datetime.time | None]:
    """
    Parse a time range string like "15:00 - 18:00" or "15:00".

    Also accepts dot-separated times like "15.00 - 17.00", an en or em dash
    between the times ("15:00 – 17:00") and 12-hour times with AM/PM
    ("10:00 AM - 4:00 PM", "4 pm", "4:00 p.m.").
    Returns (start_time, end_time) where end_time may be None.
    Raises ValueError if start_time cannot be parsed.
    """
    parts = [p.strip() for p in _TIME_RANGE_SEP_RE.split(time_str)]
    start_time = _parse_time_part(parts[0])
    if start_time is None:
        raise ValueError(f"Cannot parse time: {time_str!r}")
    end_time = _parse_time_part(parts[1]) if len(parts) >= 2 else None
    return start_time, end_time


def combine_dt(date: datetime.date, t: datetime.time) -> datetime.datetime:
    """Combine a date and time in CPH timezone, returned as UTC-aware datetime."""
    return datetime.datetime(
        date.year, date.month, date.day, t.hour, t.minute, tzinfo=CPH_TZ
    ).astimezone(datetime.UTC)


_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            ("january", "januar"),
            ("february", "februar"),
            ("march", "marts"),
            ("april",),
            ("may", "maj"),
            ("june", "juni"),
            ("july", "juli"),
            ("august",),
            ("september",),
            ("october", "oktober"),
            ("november",),
            ("december",),
        ),
        start=1,
    )
    for name in names
}
_MONTH_ALT = "|".join(sorted(_MONTHS, key=len, reverse=True))
# "23. september 2026" / "23 September 2026" / "September 23, 2026"
_TEXT_DATE_RE = re.compile(
    rf"\b(?:(\d{{1,2}})\.?\s+({_MONTH_ALT})|({_MONTH_ALT})\s+(\d{{1,2}}),?)\s+(\d{{4}})\b",
    re.IGNORECASE,
)


def text_dates(text: str) -> set[datetime.date]:
    """Return every full date written out in *text*, in Danish or English."""
    dates: set[datetime.date] = set()
    for m in _TEXT_DATE_RE.finditer(text):
        day = m.group(1) or m.group(4)
        month = _MONTHS[(m.group(2) or m.group(3)).lower()]
        try:
            dates.add(datetime.date(int(m.group(5)), month, int(day)))
        except ValueError:
            continue
    return dates


def split_sessions(record: dict, last_date: datetime.date | None) -> list[dict]:
    """Split a listing of separate sessions into one record per session.

    *last_date* is the listing's hidden end date.  When the description names
    both the first date and that last one, the listing is read as sessions on
    the dates the description names in that range, each at the listing's time
    of day.  Anything else is returned as is.
    """
    start = datetime.datetime.fromisoformat(record["start_datetime"]).astimezone(CPH_TZ)
    if last_date is None or last_date <= start.date():
        return [record]
    sessions = sorted(
        d for d in text_dates(record["description"]) if start.date() <= d <= last_date
    )
    if len(sessions) < 2 or sessions[0] != start.date() or sessions[-1] != last_date:
        return [record]

    end = (
        datetime.datetime.fromisoformat(record["end_datetime"]).astimezone(CPH_TZ)
        if record["end_datetime"]
        else None
    )
    records = []
    if end and _is_all_day(start, end):
        end = None  # each session is then a day without a time of day
    for day in sessions:
        session_end = combine_dt(day, end.time()) if end else None
        records.append(
            {
                **record,
                "start_datetime": combine_dt(day, start.time()).isoformat(),
                "end_datetime": session_end.isoformat() if session_end else None,
            }
        )
    return records


MAX_DAILY_SPLIT_DAYS = 7


def split_days(record: dict) -> list[dict]:
    """Split a short multi-day listing with a daily time into one record per day.

    The listing's time is a daily time of day ("10:00 - 16:00" on 12-13 Nov),
    so a record that ends on a later day than it starts becomes one record per
    day, each at the start and end time of day.  Runs longer than
    ``MAX_DAILY_SPLIT_DAYS`` days (exhibitions, residencies) are returned as is.
    """
    if not record["end_datetime"]:
        return [record]
    start = datetime.datetime.fromisoformat(record["start_datetime"]).astimezone(CPH_TZ)
    end = datetime.datetime.fromisoformat(record["end_datetime"]).astimezone(CPH_TZ)
    days = (end.date() - start.date()).days + 1
    # A span without a time of day has no daily time to split on.
    if days < 2 or days > MAX_DAILY_SPLIT_DAYS or _is_all_day(start, end):
        return [record]
    return [
        {
            **record,
            "start_datetime": combine_dt(
                start.date() + datetime.timedelta(days=i), start.time()
            ).isoformat(),
            "end_datetime": combine_dt(
                start.date() + datetime.timedelta(days=i), end.time()
            ).isoformat(),
        }
        for i in range(days)
    ]


def _all_day_span(
    start_date: datetime.date, end_date_str: str
) -> tuple[datetime.datetime, datetime.datetime | None]:
    """Midnight start for a listing without a time of day.

    A run over several days (a residency, "4.1.27 – 30.1.27") ends at the
    midnight after its last day, like Warehouse9's all-day events; a single
    day keeps no end.
    """
    start_dt = combine_dt(start_date, datetime.time(0, 0))
    end_date = parse_date(end_date_str) if end_date_str else None
    if end_date and end_date > start_date:
        return start_dt, combine_dt(
            end_date + datetime.timedelta(days=1), datetime.time(0, 0)
        )
    return start_dt, None


def _is_all_day(start: datetime.datetime, end: datetime.datetime) -> bool:
    """True for a span from midnight to a later midnight (no time of day)."""
    midnight = datetime.time(0, 0)
    return start.time() == midnight and end.time() == midnight and end > start


# ── Detail page ───────────────────────────────────────────────────────────────

_DESCRIPTION_SELECTOR = "div.section-event-research, div.section-event-about"
# The lead text sits in .hero-text-content, or .hero-text-content-alt in the
# "about" section of most events.
_LEAD_SELECTOR = ".hero-text-content .w-richtext, .hero-text-content-alt .w-richtext"
_ZWJ_LINE_RE = re.compile(r"^[\s​‌‍]+$", re.MULTILINE)
_BLANK_LINES_RE = re.compile(r"\n{3,}")
_FREE_RE = re.compile(r"\bfree\b(?!\s+for\b)|\bgratis\b|no charge")


def _richtext_markdown(el: Tag | None) -> str:
    """Convert a Webflow .w-richtext element to markdown, or '' if empty/hidden."""
    if not el:
        return ""
    classes = el.get("class") or []
    if "w-condition-invisible" in classes:
        return ""
    md = markdownify.markdownify(str(el), heading_style="ATX")
    # Webflow uses zero-width joiners (U+200D) to render empty paragraphs;
    # collapse those lines and any runs of blank lines they leave behind.
    md = _ZWJ_LINE_RE.sub("", md)
    md = _BLANK_LINES_RE.sub("\n\n", md)
    return md.strip()


def _section_markdown(section: Tag) -> str:
    """Render one event-detail section (heading + lead + body) as markdown."""
    heading_el = section.select_one(".section-tag")
    heading = heading_el.get_text(strip=True) if heading_el else ""
    lead = _richtext_markdown(section.select_one(_LEAD_SELECTOR))
    body = _richtext_markdown(section.select_one(".body-text-container .w-richtext"))
    if not (lead or body):
        return ""
    parts: list[str] = []
    if heading:
        parts.append(f"## {heading}")
    if lead:
        parts.append(lead)
    if body:
        parts.append(body)
    return "\n\n".join(parts)


def _artists_markdown(soup: BeautifulSoup) -> str:
    """Render the artists section: its lead, then each artist's name and bio."""
    section = soup.select_one("div.section-event-artists")
    if not section or "w-condition-invisible" in (section.get("class") or []):
        return ""
    parts: list[str] = []
    lead = _richtext_markdown(section.select_one(_LEAD_SELECTOR))
    if lead:
        parts.append(lead)
    for item in section.select(".artist-item"):
        name_el = item.select_one(".size-small-medium")
        name = name_el.get_text(" ", strip=True) if name_el else ""
        bio = _richtext_markdown(item.select_one(".w-richtext"))
        if not (name or bio):
            continue
        if name:
            parts.append(f"**{name}**")
        if bio:
            parts.append(bio)
        link = item.select_one("a.link-button-cta[href]")
        href = str(link["href"]) if link else ""
        if (
            link
            and "w-condition-invisible" not in (link.get("class") or [])
            and href.startswith(("http://", "https://"))
        ):
            parts.append(f"[Website]({href})")
    if not parts:
        return ""
    heading_el = section.select_one(".section-tag")
    heading = heading_el.get_text(strip=True) if heading_el else ""
    if heading:
        parts.insert(0, f"## {heading}")
    return "\n\n".join(parts)


def _get_info_row_value(info_div: Tag, label: str) -> str:
    """
    From the event-info block, find the row whose .row-title matches *label*
    (case-insensitive) and return the adjacent value text.
    """
    for row in info_div.select("div.info-row"):
        title_el = row.select_one("div.row-title")
        if title_el and label.lower() in title_el.get_text(strip=True).lower():
            value_el = row.find(
                lambda tag: (
                    tag.name == "div" and "size-medium" in (tag.get("class") or [])
                )
            )
            if value_el:
                return value_el.get_text(" ", strip=True)
    return ""


def scrape_detail(
    url: str,
    session: requests.Session,
    *,
    listing_start_date: str = "",
    listing_end_date: str = "",
) -> dict | None:
    """
    Scrape a single event detail page.

    ``listing_start_date`` and ``listing_end_date`` are pre-extracted from the
    calendar listing page and used as the primary date source.  The detail
    page's own end date only fills in for an untimed listing whose card hides it.

    Returns an event dict, or None on parse errors.
    """
    try:
        soup = get_soup(url, session)
    except requests.HTTPError as exc:
        log.warning("HTTP error fetching %s: %s", url, exc)
        return None

    # ── Title ─────────────────────────────────────────────────────────────────
    title_el = soup.select_one("div.section-tag")
    if not title_el:
        log.warning("No title found at %s", url)
        return None
    title = title_el.get_text(strip=True)
    if not title:
        log.warning("Empty title at %s", url)
        return None

    # ── Dates and times ───────────────────────────────────────────────────────
    info_div = soup.select_one("div.event-info")
    if not info_div:
        log.warning("No event-info block at %s", url)
        return None

    # Prefer the date passed in from the listing page (most reliable source).
    # Fall back to the legacy data-compare-dates attribute pattern, then a
    # "Date" info-row, in case the listing date is unavailable.
    start_date_str = listing_start_date
    end_date_str = listing_end_date
    date_elem = soup.select_one("[data-compare-dates='true']")
    detail_end_str = str(date_elem.get("data-end", "")) if date_elem else ""
    if not start_date_str:
        start_date_str = str(date_elem.get("data-start", "")) if date_elem else ""
        end_date_str = detail_end_str
    if not start_date_str:
        start_date_str = _get_info_row_value(info_div, "date")
        end_date_str = ""

    start_date = parse_date(start_date_str)
    if not start_date:
        log.warning("Cannot parse date %r at %s", start_date_str, url)
        return None
    # A residency's "Date" is its whole period; the worksharing is the event.
    worksharing_date = parse_date(_get_info_row_value(info_div, "worksharing"))
    if worksharing_date:
        start_date = worksharing_date
        end_date_str = detail_end_str = ""
    # The calendar card can hide a residency's end date that the detail page
    # shows.  Only a listing without a time takes it: with a time, a hidden end
    # marks a course of sessions (see split_sessions), not one long event.
    untimed_end_str = end_date_str or detail_end_str

    # Time row: look for a row labelled "time" or "Time"
    time_str = _get_info_row_value(info_div, "time")
    start_dt: datetime.datetime
    end_dt: datetime.datetime | None = None

    if time_str:
        try:
            start_time, end_time = parse_time(time_str)
            start_dt = combine_dt(start_date, start_time)
            if end_time:
                # Use end_date if available and different from start_date
                end_date = parse_date(end_date_str) if end_date_str else None
                end_day = (
                    end_date if (end_date and end_date != start_date) else start_date
                )
                end_dt = combine_dt(end_day, end_time)
        except ValueError as exc:
            log.warning("Cannot parse time %r at %s: %s", time_str, url, exc)
            start_dt, end_dt = _all_day_span(start_date, untimed_end_str)
    else:
        start_dt, end_dt = _all_day_span(start_date, untimed_end_str)

    # ── Venue / address ───────────────────────────────────────────────────────
    place_text = _get_info_row_value(info_div, "place")
    venue_name = "HAUT scene"
    venue_address = place_text[:MAX_VENUE_LENGTH]
    # No place means HAUT's own rooms; another building is not assessed.
    is_wheelchair_accessible = not place_text or HOME_BUILDING in place_text.lower()

    # ── Description ───────────────────────────────────────────────────────────
    # Detail pages have a hero (short tagline) plus zero or more body sections
    # (".section-event-research" for artistic research, ".section-event-about"
    # for the format/practice). Each contains an optional lead richtext and an
    # optional long-form richtext in .body-text-container; we collect both.
    # The artists' bios (".section-event-artists") go last, after the
    # practical "about" text.
    hero = soup.select_one("section.section-hero-event") or soup
    tagline = _richtext_markdown(hero.select_one(".hero-text-content .w-richtext"))
    sections = [_section_markdown(s) for s in soup.select(_DESCRIPTION_SELECTOR)]
    description = "\n\n".join(
        part for part in (tagline, *sections, _artists_markdown(soup)) if part
    ).strip()

    # ── Image ─────────────────────────────────────────────────────────────────
    image_url = ""
    hero_scope = soup.select_one("figure.event-hero-figure") or soup
    hero_img = hero_scope.select_one("img.hero-figure-image")
    if hero_img:
        image_url = str(hero_img.get("src", "") or "")
    if not image_url:
        video_el = hero_scope.select_one("[data-poster-url]")
        if video_el:
            image_url = str(video_el.get("data-poster-url", "") or "")

    # ── Category ──────────────────────────────────────────────────────────────
    category = "other"
    tag_el = soup.select_one("div.event-tags a.link-button-tag")
    if tag_el:
        category = CATEGORY_MAP.get(tag_el.get_text(strip=True).lower(), "other")

    # ── Price / free detection ────────────────────────────────────────────────
    # The booking block holds a hidden (w-condition-invisible) richtext for the
    # CMS field the event doesn't use, so read the visible one(s).
    booking_text = " ".join(
        el.get_text(" ", strip=True)
        for el in soup.select("div.booking-info .w-richtext")
        if "w-condition-invisible" not in (el.get("class") or [])
    ).strip()
    # get_text(" ") pads inline tags: "is <strong>FREE</strong>, but" → "FREE , but"
    booking_text = re.sub(r"\s+([,.;:!?])", r"\1", booking_text)
    price_note = booking_text[:MAX_PRICE_NOTE_LENGTH]
    # "Participation is FREE", "Free admission", "gratis adgang" — but not a
    # discount like "free for members".
    is_free = bool(re.search(_FREE_RE, booking_text.lower()))

    return {
        "title": title,
        "description": description,
        "start_datetime": start_dt.isoformat(),
        "end_datetime": end_dt.isoformat() if end_dt else None,
        "venue_name": venue_name,
        "venue_address": venue_address,
        "category": category,
        "is_free": is_free,
        "is_wheelchair_accessible": is_wheelchair_accessible,
        "price_note": price_note,
        "source_url": url,
        "external_source": EXTERNAL_SOURCE,
        "image_url": image_url,
    }


# ── Main ──────────────────────────────────────────────────────────────────────


def scrape(delay: float = 0.5) -> list[dict]:
    """Scrape the full calendar and return a list of event dicts."""
    session = make_session()
    crawl_delay = get_crawl_delay(BASE_URL)
    if crawl_delay is not None and crawl_delay > delay:
        log.info(
            "robots.txt Crawl-delay %.1fs overrides --delay %.1fs", crawl_delay, delay
        )
        delay = crawl_delay

    listing = collect_event_listing_data(session, delay)
    events: list[dict] = []
    for i, entry in enumerate(listing, 1):
        url = entry["url"]
        log.info("[%d/%d] Scraping %s", i, len(listing), url)
        result = scrape_detail(
            url,
            session,
            listing_start_date=entry["start_date_str"],
            listing_end_date=entry["end_date_str"],
        )
        if result is not None:
            last_date = parse_date(entry.get("hidden_end_date_str", ""))
            for record in split_days(result):
                events.extend(split_sessions(record, last_date))
        if i < len(listing):
            time.sleep(delay)
    log.info("Scraped %d event records from %d pages", len(events), len(listing))
    return events


def main() -> None:
    args = build_arg_parser(
        "Scrape hautscene.dk calendar",
        "hautscene_events.json",
    ).parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    events = scrape(delay=args.delay)
    write_output(events, args.output, args.dry_run)


if __name__ == "__main__":
    main()
