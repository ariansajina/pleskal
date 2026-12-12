"""Scraper for https://sydhavnteater.dk/events/kalender

Uses the Craft CMS GraphQL API at https://cms.sydhavnteater.dk/api to fetch
all events, filters to upcoming only, and outputs a JSON array of event dicts
ready for ingestion into the pleskal database.

Date ranges are expanded into individual performances.  The "When" field from
the event's dataTable section is parsed to determine which days in the run
have performances and at what time(s); "Duration" gives the end time.  The
English columns are often left empty, so the Danish ones ("Spilletid",
"Varighed", "Sted") are the fallback.

Most shows sell tickets through teaterbilletter.dk.  When an event's ticket
link points there, its performances come from that show's entry in the public
teaterbilletter.dk API instead (``/api/events/<eventNo>``): the ticketing
system lists every performance with its real time, where the CMS often gives
only a date range ("12.03-31.03.2027", no "When") or one time for every day.

Sydhavn Teater plays on several stages and in many site-specific places (parks,
streets, flats, boat tours), so wheelchair access is decided per event: its own
"Accessibility" section wins when it has one, else the stage's documented
access (see WHEELCHAIR_ACCESSIBLE_STAGES). Anything else isn't claimed.

Usage:
    uv run python scrapers/sydhavnteater.py
    uv run python scrapers/sydhavnteater.py --output events.json
    uv run python scrapers/sydhavnteater.py --dry-run   # print JSON, don't write
"""

from __future__ import annotations

import datetime
import logging
import re
import time
import zoneinfo

import markdownify
import requests

from scrapers import teaterbilletter
from scrapers.accessibility import wheelchair_access_from_text
from scrapers.base import HEADERS as PAGE_HEADERS
from scrapers.base import build_arg_parser, make_session, write_output

BASE_URL = "https://sydhavnteater.dk"
API_URL = "https://cms.sydhavnteater.dk/api"
EXTERNAL_SOURCE = "sydhavnteater"
CPH_TZ = zoneinfo.ZoneInfo("Europe/Copenhagen")

HEADERS = {
    "User-Agent": "pleskalScraper/1.0 (+https://pleskal.dk/about/)",
    "Content-Type": "application/json",
}

# A teaterbilletter.dk show page ends in the show's eventNo:
# https://teaterbilletter.dk/forestillinger/kalk-fald-152710
_TICKET_EVENT_NO_RE = re.compile(
    r"^https?://(?:www\.)?teaterbilletter\.dk/forestillinger/[^/?#]*?-(\d+)/?(?:[?#]|$)",
    re.IGNORECASE,
)

GRAPHQL_QUERY = """
{
  eventsEntries {
    ... on event_Entry {
      title
      slug
      uri
      dateFrom
      dateTo
      ticketLink
      text
      textEnglish
      stage { title }
      category { title }
      media { url }
      sections {
        ... on text_Entry {
          headline
          headlineEnglish
          text
          textEnglish
        }
        ... on dataTable_Entry {
          data {
            title
            text
            titleEnglish
            textEnglish
          }
        }
      }
    }
  }
}
"""

# The CMS only exposes a stage *name* (e.g. "Kapelscenen"), which isn't
# itself geocodable -- these physical addresses come from the venue's own
# "Find vej" (directions) page and let Event._build_geocode_query() resolve
# a stage to an actual pin instead of falling back to the theatre's default
# venue name. Keyed by stage name with whitespace stripped and lowercased,
# since the CMS and the directions page don't always agree on spacing (e.g.
# "Kapelscenen" vs. "Kapel scenen").
STAGE_ADDRESSES = {
    "kapelscenen": "Vestre Kirkegård",
    "annexscenen": "Borgbjergsvej 44",
    "foyerscenen": "Vestre Kirkegård",
    "kontor": "Wagnersvej 19",
}


# Stages with documented wheelchair access, keyed like STAGE_ADDRESSES. Spor10:
# ramp at the rear entrance, level access, wheelchair spaces and an accessible
# toilet (the venue's own ISNÆTTER page; cphstage.dk's access listing). The other
# stages publish nothing, and site-specific events are outdoors or in borrowed
# rooms, so they need a statement of their own.
WHEELCHAIR_ACCESSIBLE_STAGES = frozenset({"spor10"})


def is_open_call(event: dict) -> bool:
    """True for an open call (a call for applications, not a public event).

    The CMS files these under the stage "Open call" with a date range that is
    the application window.
    """
    stages = event.get("stage") or []
    return any(_stage_key(st.get("title") or "") == "opencall" for st in stages)


def _stage_key(venue_name: str) -> str:
    """Normalise a stage/space name: whitespace stripped, lowercased."""
    return re.sub(r"\s+", "", venue_name).lower()


def _stage_address(venue_name: str) -> str:
    """Look up the physical address for a stage/space name, if known."""
    return STAGE_ADDRESSES.get(_stage_key(venue_name), "")


# Map Craft CMS category titles → pleskal EventCategory values
CATEGORY_MAP = {
    "forestillinger": "performance",
    "forestilling": "performance",
    "aktiviteter": "other",
    "aktivitet": "other",
    "workshops": "workshop",
    "workshop": "workshop",
    "start": "other",
    "kin-festival": "other",
    "kin festival": "other",
}

# Weekday name → Python weekday number (Monday=0, Sunday=6)
_WEEKDAY_MAP = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tues": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
    # Danish, for the "Spilletid" fallback
    "man": 0,
    "mandag": 0,
    "tir": 1,
    "tirs": 1,
    "tirsdag": 1,
    "ons": 2,
    "onsdag": 2,
    "tor": 3,
    "tors": 3,
    "torsdag": 3,
    "fre": 4,
    "fredag": 4,
    "lør": 5,
    "lørdag": 5,
    "søn": 6,
    "søndag": 6,
}
_WEEKDAY_ALT = "|".join(sorted(_WEEKDAY_MAP, key=len, reverse=True))

log = logging.getLogger(__name__)


# ── API fetch ─────────────────────────────────────────────────────────────────


class APIUnavailable(RuntimeError):
    """The CMS API answered without a JSON body (twice)."""


def fetch_events(
    session: requests.Session | None = None, retry_delay: float = 10.0
) -> list[dict]:
    """POST the GraphQL query and return the raw list of event dicts.

    The session retries 5xx and 429 answers, but the CMS sometimes answers
    200 with a body that isn't JSON (empty, or an HTML error page).  That is
    retried once after *retry_delay* seconds; a second such answer raises
    :class:`APIUnavailable` naming what came back, so the failure report shows
    the body instead of a bare JSONDecodeError.
    """
    session = session or make_session()
    for attempt in (1, 2):
        resp = session.post(
            API_URL,
            headers=HEADERS,
            json={"query": GRAPHQL_QUERY},
            timeout=30,
        )
        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError:
            problem = (
                f"status {resp.status_code}, "
                f"content-type {resp.headers.get('Content-Type')!r}, "
                f"body {resp.text[:200]!r}"
            )
            log.warning(
                "Non-JSON answer from %s (try %d): %s", API_URL, attempt, problem
            )
            if attempt == 1:
                time.sleep(retry_delay)
            continue
        break
    else:
        raise APIUnavailable(f"{API_URL}: {problem}")
    if "errors" in data:
        raise RuntimeError(f"GraphQL errors: {data['errors']}")
    return data["data"]["eventsEntries"]


def ticket_event_no(event: dict) -> str | None:
    """Return the teaterbilletter.dk eventNo of the event's ticket link, if any."""
    m = _TICKET_EVENT_NO_RE.match((event.get("ticketLink") or "").strip())
    return m.group(1) if m else None


def fetch_ticket_event(session: requests.Session, event_no: str) -> dict | None:
    """Return the teaterbilletter.dk API entry for *event_no*, or None.

    A failure is logged and leaves the event to the CMS schedule, so one
    unreachable show doesn't fail the whole scrape.
    """
    try:
        resp = session.get(
            f"{teaterbilletter.API_URL}/{event_no}",
            headers=PAGE_HEADERS,
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("Cannot fetch teaterbilletter.dk event %s: %s", event_no, exc)
        return None
    if not isinstance(data, dict) or str(data.get("eventNo")) != event_no:
        log.warning("Unexpected teaterbilletter.dk response for event %s", event_no)
        return None
    return data


# ── Filtering ─────────────────────────────────────────────────────────────────


def is_upcoming(event: dict) -> bool:
    """Return True if the event's dateTo is today or in the future."""
    date_to_str = event.get("dateTo") or event.get("dateFrom")
    if not date_to_str:
        return False
    try:
        date_to = datetime.datetime.fromisoformat(date_to_str).date()
    except ValueError:
        return False
    return date_to >= datetime.date.today()


# ── Field extraction ──────────────────────────────────────────────────────────


def parse_description(event: dict) -> str:
    """
    Extract the English description as markdown.

    Prefers the first non-empty textEnglish from sections[], falls back to
    the top-level textEnglish field, then to the Danish text in the same
    order (some events are only written up in Danish).  Skips dataTable
    sections (no textEnglish on those rows in the text_Entry sense).
    """
    for field in ("textEnglish", "text"):
        for section in event.get("sections") or []:
            html = (section or {}).get(field) or ""
            if html.strip():
                return markdownify.markdownify(html, heading_style="ATX").strip()
        html = event.get(field) or ""
        if html.strip():
            return markdownify.markdownify(html, heading_style="ATX").strip()
    return ""


def _extract_row(event: dict, english_title: str, danish_titles: set[str]) -> str:
    """Return a dataTable row's value: the English text, else the Danish one.

    The CMS keeps both languages on one row; editors often fill in only the
    Danish column ("Spilletid: kl. 20.00" with an empty English "When").
    Placeholders like "tba" count as empty.
    """
    return next(_row_values(event, english_title, danish_titles), "")


def _row_values(event: dict, english_title: str, danish_titles: set[str]):
    """Yield a dataTable row's non-placeholder values, English before Danish."""
    for section in event.get("sections") or []:
        for row in (section or {}).get("data") or []:
            row = row or {}
            title_en = (row.get("titleEnglish") or "").strip().lower()
            title_da = (row.get("title") or "").strip().lower()
            if title_en != english_title and title_da not in danish_titles:
                continue
            for field in ("textEnglish", "text"):
                value = (row.get(field) or "").strip()
                if value and value.lower() not in {"tba", "tbc", "tba."}:
                    yield value


def _extract_when(event: dict) -> str:
    """Return the 'When' schedule string from the dataTable sections, or ''."""
    return _extract_row(event, "when", {"spilletid", "hvornår", "tidspunkt"})


def _headline_when(event: dict) -> str:
    """Return the first text-section headline that reads as a schedule, or ''.

    Some entries (e.g. "åben torsdag") give their time only as a heading such as
    "torsdag kl. 19.30", with no ticket link or "When" row. Ordinary headings
    don't parse into a schedule and are skipped.
    """
    for section in event.get("sections") or []:
        section = section or {}
        for field in ("headlineEnglish", "headline"):
            value = (section.get(field) or "").strip()
            if value and parse_when(value):
                return value
    return ""


# A street address line: a street number followed later by a 4-digit postcode
# ("Borgbjergsvej 44, 2450 København").
_ADDRESS_LINE_RE = re.compile(r"\d+[A-Za-z]?\b.*\b\d{4}\b")


def _where_venue(event: dict) -> tuple[str, str]:
    """Return (venue name, address line) from the 'Where' row.

    Editors sometimes put only the stage's address in one language column
    ("— Borgbjergsvej 44, 2450 København" as the English "Where", "ANNEX
    SCENEN" as the Danish one), so lines that start with a dash or read as a
    street address aren't taken as the venue name; the first such line is
    returned as the address. Either part may be ''.
    """
    venue = address = ""
    for value in _row_values(event, "where", {"sted", "hvor"}):
        for line in value.splitlines():
            line = line.strip()
            stripped = line.lstrip("—–- ").strip()
            if not stripped:
                continue
            if line[0] in "—–-" or _ADDRESS_LINE_RE.search(stripped):
                address = address or stripped
            elif not venue:
                venue = line
    return venue, address


def _accessibility_note(event: dict) -> str:
    """Return the event's own "Accessibility" text section as plain text, or ''.

    Editors write these per event ("ISNÆTTER is accessible for wheelchair users
    ..."), in both languages; both are kept so either can carry the statement.
    """
    for section in event.get("sections") or []:
        section = section or {}
        if "accessib" not in (section.get("headlineEnglish") or "").lower():
            continue
        html = f"{section.get('text') or ''}\n{section.get('textEnglish') or ''}"
        return re.sub(r"<[^>]+>", "\n", html)
    return ""


def _is_wheelchair_accessible(event: dict, venue_name: str) -> bool:
    """Whether the event is wheelchair accessible: its own statement, else its stage."""
    stated = wheelchair_access_from_text(_accessibility_note(event))
    if stated is not None:
        return stated
    return _stage_key(venue_name).split(",")[0] in WHEELCHAIR_ACCESSIBLE_STAGES


def _extract_duration(event: dict) -> datetime.timedelta | None:
    """Return the running time from the 'Duration' row ("1 hour and 15 min.")."""
    value = _extract_row(event, "duration", {"varighed"}).lower()
    hours = re.search(r"(\d+)\s*(?:hours?|timer?|t)\b", value)
    minutes = re.search(r"(\d+)\s*(?:minutes?|minutter|min)\b", value)
    if not (hours or minutes):
        return None
    return datetime.timedelta(
        hours=int(hours.group(1)) if hours else 0,
        minutes=int(minutes.group(1)) if minutes else 0,
    )


def _parse_time(token: str) -> datetime.time | None:
    """
    Parse a time token like '20.00', '18:00', '4.00 pm', '4 pm' into a
    datetime.time.  Returns None on failure.
    """
    token = token.strip().lower()
    # Handle "4 pm" / "4:00 pm" / "4.00 pm"
    # "4:00 PM — 6:00 PM": the start's am/pm is what counts, not the token end
    am_pm_m = re.match(r"(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)\b", token)
    if am_pm_m:
        hour = int(am_pm_m.group(1))
        minute = int(am_pm_m.group(2) or 0)
        if am_pm_m.group(3) == "pm" and hour != 12:
            hour += 12
        elif am_pm_m.group(3) == "am" and hour == 12:
            hour = 0
        try:
            return datetime.time(hour, minute)
        except ValueError:
            return None
    # Handle "20.00", "20:00", "20.00-22.00" (take first)
    m = re.match(r"(\d{1,2})[.:](\d{2})", token)
    if m:
        try:
            return datetime.time(int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    # Plain hour like "20"
    plain_m = re.match(r"^(\d{1,2})$", token)
    if plain_m:
        try:
            return datetime.time(int(plain_m.group(1)), 0)
        except ValueError:
            return None
    return None


def _parse_times_from_clause(clause: str) -> list[datetime.time]:
    """
    Extract all time values from a clause like 'at 16.00 & 18.00' or
    '19.30, 20.00 & 20.30'.
    """
    times: list[datetime.time] = []
    # Remove leading 'at', 'kl.', 'kl'.  Note: the trailing '.' in 'kl.' is
    # not itself a word character, so a trailing \b after \.? never actually
    # matches when the period is present (no word boundary between '.' and
    # the following space) — leaving a stray '.' that breaks time parsing.
    clause = re.sub(r"\b(?:at|kl)\.?", " ", clause, flags=re.IGNORECASE).strip()
    # Split on separators: &, ,, +, 'and'/'og', whitespace sequences
    tokens = re.split(r"[&,+]|\b(?:and|og)\b", clause, flags=re.IGNORECASE)
    for tok in tokens:
        t = _parse_time(tok.strip())
        if t is not None:
            times.append(t)
    return times


def parse_when(
    when_str: str,
) -> dict[int, list[datetime.time]] | None:
    """
    Parse the "When" schedule string and return a mapping of
    weekday → list[time] (Monday=0, Sunday=6).

    Returns None if the string cannot be parsed (caller falls back to
    midnight for every day in the run).

    Handles these patterns (non-exhaustively):
      "at 20.00"                           → all days: [20:00]
      "20.00"                              → all days: [20:00]
      "at 16.00 & 18.00"                  → all days: [16:00, 18:00]
      "Tue — Sat at 20.00"                → Tue-Sat: [20:00]
      "Tue, Thu & Fri at 20.00 — Wed at 17.00 — Sat at 16.00"
                                           → Tue/Thu/Fri: [20:00], Wed: [17:00], Sat: [16:00]
      "Tues-Fri at 18.00"                 → Tue-Fri: [18:00]
      "Every Tuesday at 15.00 — 17.00"   → all Tue: [15:00]  (17.00 is end time)
      "Wed - Thur at 19.30, 20.00 & 20.30" → Wed/Thu: [19:30, 20:00, 20:30]
      "Thur & Fri at 19.00 and Sat at 15.00" → Thu/Fri: [19:00], Sat: [15:00]
      "Tors & fre kl. 19.00 og lørdag kl. 15.00" (Danish, same)
      "Every Tuesday at 4:00 PM — 6:00 PM" → all Tue: [16:00]
    """
    if not when_str:
        return None

    # Normalise dashes and whitespace
    s = when_str.replace("\u2013", "—").replace("\u2014", "—").strip()

    # Remove "Every " prefix
    s = re.sub(r"\bEvery\b\s*", "", s, flags=re.IGNORECASE).strip()

    # If no weekday token found, treat as "all days at <time>"
    has_weekday = bool(re.search(rf"\b(?:{_WEEKDAY_ALT})\b", s, re.IGNORECASE))
    if not has_weekday:
        # Extract times
        times = _parse_times_from_clause(s)
        if not times:
            return None
        # Return wildcard: None key means "every day"
        return {-1: times}

    # Split the string into "clause segments" — each clause is a weekday spec
    # followed by a time spec.  Clauses are separated by " — " / " - " where the
    # next token is alphabetic (i.e. starts a new weekday group, not a time range).
    #
    # Complication: "Tue — Sat at 20.00" should be a RANGE, not two segments.
    # We detect this by checking whether the token after the separator looks like
    # a weekday AND the preceding token also looks like a lone weekday (no time).
    # We therefore split lazily: first re-join any "orphan weekday — weekday" pairs.
    #
    # "Thur & Fri at 19.00 and Sat at 15.00" also starts a new clause at an
    # "and"/"og" that follows a time; before a time ("Tue and Thu at 19.00")
    # it just lists days.
    s = re.sub(
        rf"(\d)(\s*(?:am|pm)?)\s+(?:and|og)\s+(?=(?:{_WEEKDAY_ALT})\b)",
        r"\1\2 — ",
        s,
        flags=re.IGNORECASE,
    )
    raw_segments = re.split(r"\s+[—–-]\s+(?=[A-Za-zæøåÆØÅ])", s)

    # Re-join consecutive segments where the first has no time (it's the range start)
    segments: list[str] = []
    i = 0
    while i < len(raw_segments):
        seg = raw_segments[i]
        # Check if this segment contains a digit (time component)
        if not re.search(r"\d", seg) and i + 1 < len(raw_segments):
            # This segment is pure weekday text — check if next segment starts
            # with a weekday too (range: "Tue — Sat at 20.00")
            next_seg = raw_segments[i + 1]
            next_first_word = re.match(r"(\w+)", next_seg)
            if next_first_word and next_first_word.group(1).lower() in _WEEKDAY_MAP:
                # Merge: "Tue — Sat at 20.00"
                segments.append(seg + " — " + next_seg)
                i += 2
                continue
        segments.append(seg)
        i += 1

    result: dict[int, list[datetime.time]] = {}

    for segment in segments:
        segment = segment.strip()

        # Separate the weekday part from the time part.
        # Split on first occurrence of 'at' or 'kl' followed by a time.
        time_split = re.split(
            r"\s+(?:at|kl\.?)\s*", segment, maxsplit=1, flags=re.IGNORECASE
        )
        if len(time_split) == 2:
            days_part, times_part = time_split
        else:
            # Format "Tue — Sat 20.00" without 'at' — find first time-like token
            m = re.search(r"(\d{1,2}[.:]\d{2})", segment)
            if m:
                days_part = segment[: m.start()].strip()
                times_part = segment[m.start() :].strip()
            else:
                continue

        times = _parse_times_from_clause(times_part)
        if not times:
            continue

        # Parse the days part — may be a range "Tue — Sat" or list "Tue, Thu & Fri"
        # First check for a range (two weekday names separated by — or -)
        range_m = re.match(
            r"^(\w+)\s*[—–-]\s*(\w+)$",
            days_part.strip(),
            re.IGNORECASE,
        )
        if range_m:
            start_name = range_m.group(1).lower()
            end_name = range_m.group(2).lower()
            start_wd = _WEEKDAY_MAP.get(start_name)
            end_wd = _WEEKDAY_MAP.get(end_name)
            if start_wd is not None and end_wd is not None:
                # Expand range, wrapping around week if needed
                wd = start_wd
                while True:
                    result.setdefault(wd, []).extend(times)
                    if wd == end_wd:
                        break
                    wd = (wd + 1) % 7
                continue

        # Otherwise parse as list: "Tue, Thu & Fri"
        day_tokens = re.split(r"[,&+]|\b(?:and|og)\b", days_part, flags=re.IGNORECASE)
        found_any = False
        for tok in day_tokens:
            tok = tok.strip().lower()
            wd = _WEEKDAY_MAP.get(tok)
            if wd is not None:
                result.setdefault(wd, []).extend(times)
                found_any = True

        if not found_any:
            log.debug("Could not parse weekday segment %r in %r", days_part, when_str)

    return {wd: sorted(set(times)) for wd, times in result.items()} or None


def _normalize_dt(iso_str: str) -> datetime.datetime:
    """
    Parse an ISO 8601 datetime string and normalise to midnight CPH.

    The API always returns 07:00 UTC (= 09:00 CPH) as a placeholder time.
    We treat all sydhavnteater events as all-day unless parse_when provides a
    specific time.
    """
    dt = datetime.datetime.fromisoformat(iso_str)
    return (
        dt.astimezone(CPH_TZ)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(datetime.UTC)
    )


def _dt_at_time(date: datetime.date, t: datetime.time) -> datetime.datetime:
    """Combine a date and a CPH wall-clock time into a UTC-aware datetime."""
    return datetime.datetime(
        date.year, date.month, date.day, t.hour, t.minute, tzinfo=CPH_TZ
    ).astimezone(datetime.UTC)


Slot = tuple[datetime.datetime, datetime.datetime | None]


def _schedule_slots(
    start_date: datetime.date,
    end_date: datetime.date,
    schedule: dict[int, list[datetime.time]] | None,
    duration: datetime.timedelta | None,
) -> list[Slot]:
    """Expand the CMS date range and "When" schedule into (start, end) slots.

    Without a schedule every day of the run gets an all-day placeholder at
    midnight with no end.
    """
    slots: list[Slot] = []
    current = start_date
    while current <= end_date:
        if schedule is None:
            times: list[datetime.time] = []
        elif -1 in schedule:
            # All-days wildcard
            times = schedule[-1]
        else:
            times = schedule.get(current.weekday(), [])
            if not times:
                current += datetime.timedelta(days=1)
                continue

        if times:
            slots.extend(
                (start_dt, start_dt + duration if duration else None)
                for start_dt in (_dt_at_time(current, t) for t in times)
            )
        else:
            # Midnight fallback: an all-day placeholder, so no end time
            midnight = datetime.datetime(
                current.year,
                current.month,
                current.day,
                0,
                0,
                tzinfo=CPH_TZ,
            ).astimezone(datetime.UTC)
            slots.append((midnight, None))

        current += datetime.timedelta(days=1)
    return slots


def _ticket_slots(
    ticket_event: dict, duration: datetime.timedelta | None
) -> list[Slot]:
    """Return a (start, end) slot per public performance in the ticketing API.

    The CMS "Duration" row wins; else the API's running time; else no end.
    """
    if duration is None:
        minutes = ticket_event.get("durationInMinutes") or 0
        duration = datetime.timedelta(minutes=minutes) if minutes > 0 else None
    return [
        (start_dt, start_dt + duration if duration else None)
        for start_dt in (
            t.astimezone(datetime.UTC) for t in teaterbilletter.show_times(ticket_event)
        )
    ]


def build_records(event: dict, ticket_event: dict | None = None) -> list[dict]:
    """
    Map a raw API event dict to a list of pleskal event record dicts — one per
    performance.  Returns an empty list if essential fields are missing.

    *ticket_event* is the show's teaterbilletter.dk API entry (see
    ``fetch_ticket_event``); when it lists performances, those are the
    records.  Otherwise date ranges (dateFrom→dateTo) are expanded day by day:
    the "When" field determines which weekdays have performances and at what
    time(s); a day with several shows (e.g. "at 16.00 & 18.00") gets one
    record per show.  The "Duration" row, when present, sets each timed
    record's end.
    """
    if is_open_call(event):
        log.info("Skipping open call: %s", event.get("slug"))
        return []

    # CMS titles carry editor artefacts: zero-width joiners and doubled spaces
    # ("Skæbnen  \u200d- en spøgelseshistorie i VR").
    title = re.sub(r"[\u200b-\u200d\ufeff]", "", event.get("title") or "")
    title = re.sub(r"\s+", " ", title).strip()
    if not title:
        log.warning("Skipping event with no title: %s", event.get("slug"))
        return []

    uri = event.get("uri") or ""
    source_url = f"{BASE_URL}/{uri}" if uri else ""
    if not source_url:
        log.warning("Skipping event with no URI: %s", title)
        return []

    date_from_str = event.get("dateFrom")
    if not date_from_str:
        log.warning("Skipping event with no dateFrom: %s", title)
        return []

    try:
        start_date = datetime.datetime.fromisoformat(date_from_str).date()
    except ValueError as exc:
        log.warning("Cannot parse dateFrom %r for %s: %s", date_from_str, title, exc)
        return []

    date_to_str = event.get("dateTo") or date_from_str
    try:
        end_date = datetime.datetime.fromisoformat(date_to_str).date()
    except ValueError:
        end_date = start_date

    if end_date < start_date:
        end_date = start_date

    stages = event.get("stage") or []
    stage_title = stages[0]["title"] if stages else ""
    venue_name = stage_title or "Sydhavn Teater"
    where_venue, where_address = _where_venue(event)
    # The "Where" row names the place, unless it only restates the stage
    # (often in capitals, "ANNEX SCENEN"): then keep the stage's own spelling.
    if where_venue and _stage_key(where_venue) != _stage_key(stage_title):
        venue_name = where_venue
    venue_address = _stage_address(venue_name) or where_address

    categories = event.get("category") or []
    raw_category = categories[0]["title"].lower() if categories else ""
    category = CATEGORY_MAP.get(raw_category, "other")

    media = event.get("media") or []
    image_url = media[0]["url"] if media else ""

    ticket_link = event.get("ticketLink") or ""
    is_free = not bool(ticket_link)

    description = parse_description(event)

    when_str = _extract_when(event) or _headline_when(event)
    schedule = parse_when(when_str)  # {weekday: [times]} or None
    duration = _extract_duration(event)

    slots = _ticket_slots(ticket_event, duration) if ticket_event else []
    if not slots:
        slots = _schedule_slots(start_date, end_date, schedule, duration)

    is_wheelchair_accessible = _is_wheelchair_accessible(event, venue_name)
    return [
        {
            "title": title,
            "description": description,
            "start_datetime": start_dt.isoformat(),
            "end_datetime": end_dt.isoformat() if end_dt else None,
            "venue_name": venue_name,
            "venue_address": venue_address,
            "category": category,
            "is_free": is_free,
            "is_wheelchair_accessible": is_wheelchair_accessible,
            "price_note": "",
            "source_url": source_url,
            "external_source": EXTERNAL_SOURCE,
            "image_url": image_url,
        }
        for start_dt, end_dt in slots
    ]


# ── Main ──────────────────────────────────────────────────────────────────────


def scrape() -> list[dict]:
    """Fetch all events from the API, filter to upcoming, and return records."""
    session = make_session()
    raw_events = fetch_events(session)
    log.info("Fetched %d events from API", len(raw_events))

    upcoming = [e for e in raw_events if is_upcoming(e)]
    log.info("%d upcoming events after date filter", len(upcoming))

    records: list[dict] = []
    for event in upcoming:
        event_no = ticket_event_no(event)
        ticket_event = fetch_ticket_event(session, event_no) if event_no else None
        event_records = build_records(event, ticket_event)
        records.extend(event_records)
        if event_records:
            log.debug(
                "  %s → %d record(s)", event.get("title", "?"), len(event_records)
            )

    log.info("Built %d event records", len(records))
    return records


def main() -> None:
    args = build_arg_parser(
        "Scrape sydhavnteater.dk calendar",
        "sydhavnteater_events.json",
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
