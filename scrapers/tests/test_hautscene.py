"""Unit tests for scrapers/hautscene.py helper functions."""

from __future__ import annotations

import datetime
import zoneinfo
from unittest.mock import MagicMock, patch

import pytest
import requests
from bs4 import BeautifulSoup

from scrapers.hautscene import (
    _get_info_row_value,
    _next_page_url,
    collect_event_listing_data,
    collect_event_urls,
    combine_dt,
    parse_date,
    parse_time,
    scrape,
    scrape_detail,
    split_days,
    split_sessions,
    text_dates,
)

CPH_TZ = zoneinfo.ZoneInfo("Europe/Copenhagen")


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def _mock_session(html: str) -> MagicMock:
    session = MagicMock()
    resp = MagicMock()
    resp.text = html
    resp.raise_for_status.return_value = None
    session.get.return_value = resp
    return session


# ── parse_date ────────────────────────────────────────────────────────────────


def test_parse_date_standard():
    assert parse_date("24.3.26") == datetime.date(2026, 3, 24)


def test_parse_date_zero_padded():
    assert parse_date("01.03.26") == datetime.date(2026, 3, 1)


def test_parse_date_end_of_year():
    assert parse_date("31.12.27") == datetime.date(2027, 12, 31)


def test_parse_date_invalid_returns_none():
    assert parse_date("not-a-date") is None


def test_parse_date_empty_returns_none():
    assert parse_date("") is None


def test_parse_date_invalid_day_returns_none():
    assert parse_date("32.01.26") is None


def test_parse_date_four_digit_year():
    assert parse_date("24.03.2026") == datetime.date(2026, 3, 24)


def test_parse_date_iso_format():
    assert parse_date("2026-03-24") == datetime.date(2026, 3, 24)


def test_parse_date_iso_invalid_month_returns_none():
    assert parse_date("2026-13-01") is None


def test_parse_date_month_name_format():
    """'June 18, 2026' — the format used on the HAUT calendar listing page."""
    assert parse_date("June 18, 2026") == datetime.date(2026, 6, 18)


def test_parse_date_month_name_january():
    assert parse_date("January 1, 2027") == datetime.date(2027, 1, 1)


def test_parse_date_month_name_invalid_returns_none():
    assert parse_date("Octember 5, 2026") is None


# ── parse_time ────────────────────────────────────────────────────────────────


def test_parse_time_range():
    start, end = parse_time("15:00 - 18:00")
    assert start == datetime.time(15, 0)
    assert end == datetime.time(18, 0)


def test_parse_time_single():
    start, end = parse_time("19:30")
    assert start == datetime.time(19, 30)
    assert end is None


def test_parse_time_midnight():
    start, end = parse_time("00:00 - 01:00")
    assert start == datetime.time(0, 0)
    assert end == datetime.time(1, 0)


def test_parse_time_dot_separator():
    start, end = parse_time("15.00 - 17.00")
    assert start == datetime.time(15, 0)
    assert end == datetime.time(17, 0)


@pytest.mark.parametrize("dash", ["–", "—"])
def test_parse_time_en_and_em_dash(dash):
    start, end = parse_time(f"15:00 {dash} 17:00")
    assert start == datetime.time(15, 0)
    assert end == datetime.time(17, 0)


@pytest.mark.parametrize(
    ("text", "start", "end"),
    [
        ("10:00 AM - 4:00 PM", (10, 0), (16, 0)),
        ("12:00 PM - 1:30 PM", (12, 0), (13, 30)),
        ("12:30 AM - 1:00 AM", (0, 30), (1, 0)),
        ("10am-4pm", (10, 0), (16, 0)),
        ("10:00 a.m. – 4:00 p.m.", (10, 0), (16, 0)),
        ("4 pm", (16, 0), None),
    ],
)
def test_parse_time_am_pm(text, start, end):
    got_start, got_end = parse_time(text)
    assert got_start == datetime.time(*start)
    assert got_end == (datetime.time(*end) if end else None)


@pytest.mark.parametrize("text", ["13:00 PM", "0 AM", "10"])
def test_parse_time_invalid_am_pm_raises(text):
    with pytest.raises(ValueError):
        parse_time(text)


def test_parse_time_invalid_raises():
    with pytest.raises(ValueError):
        parse_time("not-a-time")


# ── combine_dt ────────────────────────────────────────────────────────────────


def test_combine_dt_returns_utc():
    date = datetime.date(2026, 6, 1)
    t = datetime.time(20, 0)
    result = combine_dt(date, t)
    assert result.tzinfo is datetime.UTC
    # 20:00 CPH (CEST = UTC+2) → 18:00 UTC
    assert result.hour == 18


def test_combine_dt_winter_time():
    # January: CET = UTC+1
    date = datetime.date(2026, 1, 15)
    t = datetime.time(20, 0)
    result = combine_dt(date, t)
    assert result.hour == 19  # 20:00 CET → 19:00 UTC


# ── _next_page_url ────────────────────────────────────────────────────────────


def test_next_page_url_finds_next():
    html = """
    <html><body>
      <a href="/en/calendar?events_page=2">Page 2</a>
      <a href="/en/calendar?events_page=3">Page 3</a>
    </body></html>
    """
    result = _next_page_url(_soup(html), "https://www.hautscene.dk/en/calendar")
    assert result is not None
    assert "events_page=3" in result


def test_next_page_url_no_links_returns_none():
    html = "<html><body><a href='/en/about/'>About</a></body></html>"
    result = _next_page_url(_soup(html), "https://www.hautscene.dk/en/calendar")
    assert result is None


def test_next_page_url_already_on_last_page_returns_none():
    # Current page is 3; only links to page 2 (lower) — should return None
    html = '<html><body><a href="/en/calendar?events_page=2">Page 2</a></body></html>'
    result = _next_page_url(
        _soup(html), "https://www.hautscene.dk/en/calendar?events_page=3"
    )
    assert result is None


# ── _get_info_row_value ───────────────────────────────────────────────────────


def test_get_info_row_value_found():
    html = """
    <div class="event-info">
      <div class="info-row">
        <div class="row-title">Time</div>
        <div class="size-medium">15:00 - 18:00</div>
      </div>
    </div>
    """
    info_div = _soup(html).select_one("div.event-info")
    assert info_div is not None
    assert _get_info_row_value(info_div, "time") == "15:00 - 18:00"


def test_get_info_row_value_case_insensitive():
    html = """
    <div class="event-info">
      <div class="info-row">
        <div class="row-title">Place</div>
        <div class="size-medium">Copenhagen</div>
      </div>
    </div>
    """
    info_div = _soup(html).select_one("div.event-info")
    assert info_div is not None
    assert _get_info_row_value(info_div, "PLACE") == "Copenhagen"


def test_get_info_row_value_not_found_returns_empty():
    html = '<div class="event-info"></div>'
    info_div = _soup(html).select_one("div.event-info")
    assert info_div is not None
    assert _get_info_row_value(info_div, "time") == ""


# ── collect_event_listing_data / collect_event_urls ───────────────────────────

# Realistic card HTML reflecting the actual HAUT Webflow structure:
#   div.calendar-event-teaser > div.event-teaser-content > a + div.event-teaser-date
_LISTING_HTML_WITH_DATES = """
<html><body>
  <div class="calendar-container">
    <div class="calendar-event-teaser">
      <div class="event-teaser-content">
        <a href="/en/events/show-one">Show One</a>
        <div class="event-teaser-date" data-compare-dates="true">
          <div class="w-embed"><style>.x{}</style></div>
          <div>June 18, 2026</div>
          <div class="date-divider w-condition-invisible">-</div>
          <div class="end-date w-condition-invisible">June 18, 2026</div>
        </div>
      </div>
    </div>
    <div class="calendar-event-teaser">
      <div class="event-teaser-content">
        <a href="/en/events/show-two">Show Two</a>
        <div class="event-teaser-date" data-compare-dates="true">
          <div class="w-embed"><style>.x{}</style></div>
          <div>June 20, 2026</div>
          <div class="date-divider">-</div>
          <div class="end-date">June 22, 2026</div>
        </div>
      </div>
    </div>
    <div class="calendar-event-teaser">
      <div class="event-teaser-content">
        <a href="/en/about/">Not an event</a>
      </div>
    </div>
  </div>
</body></html>
"""


def test_collect_event_listing_data_extracts_dates():
    session = _mock_session(_LISTING_HTML_WITH_DATES)
    data = collect_event_listing_data(session)
    assert len(data) == 2
    assert data[0]["url"] == "https://www.hautscene.dk/en/events/show-one"
    assert data[0]["start_date_str"] == "June 18, 2026"
    assert data[0]["end_date_str"] == ""  # w-condition-invisible → same-day, no end
    assert data[1]["url"] == "https://www.hautscene.dk/en/events/show-two"
    assert data[1]["start_date_str"] == "June 20, 2026"
    assert data[1]["end_date_str"] == "June 22, 2026"  # visible → multi-day
    assert data[0]["hidden_end_date_str"] == "June 18, 2026"
    assert data[1]["hidden_end_date_str"] == ""


def test_collect_event_listing_data_skips_invisible_links():
    """Links with w-condition-invisible are duplicate hidden elements; skip them."""
    html = """
    <html><body>
      <div class="calendar-container">
        <div class="calendar-event-teaser">
          <a href="/en/events/real-show">Visible</a>
          <a class="w-condition-invisible" href="/en/events/real-show">Hidden</a>
        </div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    data = collect_event_listing_data(session)
    assert len(data) == 1


def test_collect_event_urls_single_page():
    html = """
    <html><body>
      <div class="calendar-container">
        <div class="calendar-event-teaser">
          <a href="/en/events/my-show">My Show</a>
        </div>
        <div class="calendar-event-teaser">
          <a href="/en/events/another-event">Another</a>
        </div>
        <div class="calendar-event-teaser">
          <a href="/en/about/">Not an event</a>
        </div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    urls = collect_event_urls(session)
    assert len(urls) == 2
    assert "https://www.hautscene.dk/en/events/my-show" in urls


def test_collect_event_urls_deduplicates():
    html = """
    <html><body>
      <div class="calendar-container">
        <div class="calendar-event-teaser"><a href="/en/events/same-show">A</a></div>
        <div class="calendar-event-teaser"><a href="/en/events/same-show">B</a></div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    urls = collect_event_urls(session)
    assert len(urls) == 1


def test_collect_event_urls_ignores_the_archive_pager():
    # The archive paginates on its own; its pager must not make the scraper
    # re-fetch the calendar once per archive page.
    html = """
    <html><body>
      <div class="calendar-container">
        <div class="calendar-event-teaser"><a href="/en/events/upcoming">A</a></div>
      </div>
      <div class="calendar-archive">
        <div class="calendar-event-teaser"><a href="/en/events/past">B</a></div>
        <a href="?e593248d_page=2">Next</a>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    urls = collect_event_urls(session, delay=0)
    assert urls == ["https://www.hautscene.dk/en/events/upcoming"]
    assert session.get.call_count == 1


def test_collect_event_urls_follows_the_upcoming_pager():
    page1 = """
    <html><body><div class="calendar-container">
      <div class="calendar-event-teaser"><a href="/en/events/one">A</a></div>
      <a href="?a1b2_page=2">Next</a>
    </div></body></html>
    """
    page2 = """
    <html><body><div class="calendar-container">
      <div class="calendar-event-teaser"><a href="/en/events/two">B</a></div>
    </div></body></html>
    """
    session = MagicMock()
    responses = []
    for html in (page1, page2):
        resp = MagicMock()
        resp.text = html
        responses.append(resp)
    session.get.side_effect = responses
    urls = collect_event_urls(session, delay=0)
    assert urls == [
        "https://www.hautscene.dk/en/events/one",
        "https://www.hautscene.dk/en/events/two",
    ]


def test_collect_event_urls_http_error_breaks_loop():
    session = MagicMock()
    session.get.return_value.raise_for_status.side_effect = requests.HTTPError("503")
    urls = collect_event_urls(session)
    assert urls == []


# ── scrape_detail ─────────────────────────────────────────────────────────────

_MINIMAL_EVENT_HTML = """
<html><body>
  <div class="section-tag">My Workshop</div>
  <div class="event-info">
    <div data-compare-dates="true" data-start="24.3.26" data-end="24.3.26"></div>
    <div class="info-row">
      <div class="row-title">Time</div>
      <div class="size-medium">15:00 - 17:00</div>
    </div>
  </div>
</body></html>
"""


def test_scrape_detail_returns_event():
    session = _mock_session(_MINIMAL_EVENT_HTML)
    result = scrape_detail("https://www.hautscene.dk/en/events/my-workshop", session)
    assert result is not None
    assert result["title"] == "My Workshop"
    assert result["external_source"] == "hautscene"
    # No separate place: HAUT's own rooms in Thoravej 29, which is step-free.
    assert result["is_wheelchair_accessible"] is True


def _event_html_at(place: str) -> str:
    return _MINIMAL_EVENT_HTML.replace(
        '<div class="info-row">',
        f"""<div class="info-row">
      <div class="row-title">Place</div>
      <div class="size-medium">{place}</div>
    </div>
    <div class="info-row">""",
        1,
    )


@pytest.mark.parametrize(
    ("place", "expected"),
    [
        ("HAUT, Blackbox, Thoravej 29", True),
        ("Thoravej 29, lokale 3.1", True),
        ("Kunsthal Charlottenborg, Nyhavn 2", False),
    ],
)
def test_scrape_detail_wheelchair_access_follows_the_place(place, expected):
    session = _mock_session(_event_html_at(place))
    result = scrape_detail("https://www.hautscene.dk/en/events/my-workshop", session)
    assert result is not None
    assert result["venue_address"] == place
    assert result["is_wheelchair_accessible"] is expected


def test_scrape_detail_listing_date_used_when_detail_has_none():
    """listing_start_date is the primary source; detail page needs no date element."""
    html = """
    <html><body>
      <div class="section-tag">My Event</div>
      <div class="event-info">
        <div class="info-row">
          <div class="row-title">time</div>
          <div class="size-medium">17.00-21.00</div>
        </div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail(
        "https://www.hautscene.dk/en/events/x",
        session,
        listing_start_date="June 18, 2026",
    )
    assert result is not None
    dt = datetime.datetime.fromisoformat(result["start_datetime"])
    assert dt.astimezone(CPH_TZ).date() == datetime.date(2026, 6, 18)
    assert dt.astimezone(CPH_TZ).hour == 17


def test_scrape_detail_residency_is_dated_on_its_worksharing():
    """The "Date" row spans the residency; the worksharing row is the event."""
    html = """
    <html><body>
      <div class="section-tag">In Connection</div>
      <div class="event-info">
        <div class="info-row">
          <div class="row-title">Date</div>
          <div data-compare-dates="true" data-start="19.10.26" data-end="1.11.26">
            <div class="size-medium">19.10.26</div>
            <div class="size-medium">1.11.26</div>
          </div>
        </div>
        <div class="info-row">
          <div class="row-title">Worksharing</div>
          <div class="size-medium">28.10.26</div>
        </div>
        <div class="info-row">
          <div class="row-title">time</div>
          <div class="size-medium">15:00 - 17:00</div>
        </div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail(
        "https://www.hautscene.dk/en/events/in-connection",
        session,
        listing_start_date="October 19, 2026",
        listing_end_date="",
    )
    assert result is not None
    start = datetime.datetime.fromisoformat(result["start_datetime"]).astimezone(CPH_TZ)
    end = datetime.datetime.fromisoformat(result["end_datetime"]).astimezone(CPH_TZ)
    assert start == datetime.datetime(2026, 10, 28, 15, 0, tzinfo=CPH_TZ)
    assert end == datetime.datetime(2026, 10, 28, 17, 0, tzinfo=CPH_TZ)


def test_scrape_detail_empty_worksharing_row_is_ignored():
    html = """
    <html><body>
      <div class="section-tag">In Process</div>
      <div class="event-info">
        <div class="info-row">
          <div class="row-title">Worksharing</div>
          <div class="size-medium"></div>
        </div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail(
        "https://www.hautscene.dk/en/events/x",
        session,
        listing_start_date="October 5, 2026",
    )
    assert result is not None
    start = datetime.datetime.fromisoformat(result["start_datetime"])
    assert start.astimezone(CPH_TZ).date() == datetime.date(2026, 10, 5)


def test_scrape_detail_http_error_returns_none():
    session = MagicMock()
    session.get.return_value.raise_for_status.side_effect = requests.HTTPError("404")
    assert scrape_detail("https://www.hautscene.dk/en/events/x", session) is None


def test_scrape_detail_no_title_returns_none():
    html = """
    <html><body>
      <div class="event-info">
        <div data-compare-dates="true" data-start="24.3.26"></div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    assert scrape_detail("https://www.hautscene.dk/en/events/x", session) is None


def test_scrape_detail_empty_title_returns_none():
    html = """
    <html><body>
      <div class="section-tag">   </div>
      <div class="event-info">
        <div data-compare-dates="true" data-start="24.3.26"></div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    assert scrape_detail("https://www.hautscene.dk/en/events/x", session) is None


def test_scrape_detail_no_event_info_returns_none():
    html = "<html><body><div class='section-tag'>Title</div></body></html>"
    session = _mock_session(html)
    assert scrape_detail("https://www.hautscene.dk/en/events/x", session) is None


def test_scrape_detail_bad_date_returns_none():
    html = """
    <html><body>
      <div class="section-tag">My Event</div>
      <div class="event-info">
        <div data-compare-dates="true" data-start="not-a-date"></div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    assert scrape_detail("https://www.hautscene.dk/en/events/x", session) is None


def test_scrape_detail_missing_date_elem_returns_none():
    html = """
    <html><body>
      <div class="section-tag">My Event</div>
      <div class="event-info"></div>
    </body></html>
    """
    session = _mock_session(html)
    assert scrape_detail("https://www.hautscene.dk/en/events/x", session) is None


def test_scrape_detail_date_elem_outside_info_div():
    """data-compare-dates may appear outside div.event-info (whole-page search)."""
    html = """
    <html><body>
      <div class="section-tag">My Event</div>
      <div class="event-info"></div>
      <div data-compare-dates="true" data-start="24.3.26"></div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail("https://www.hautscene.dk/en/events/x", session)
    assert result is not None
    assert result["title"] == "My Event"


def test_scrape_detail_date_from_info_row_fallback():
    """Falls back to a 'Date' info row when data-compare-dates element is absent."""
    html = """
    <html><body>
      <div class="section-tag">My Event</div>
      <div class="event-info">
        <div class="info-row">
          <div class="row-title">Date</div>
          <div class="size-medium">24.3.26</div>
        </div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail("https://www.hautscene.dk/en/events/x", session)
    assert result is not None
    dt = datetime.datetime.fromisoformat(result["start_datetime"])
    assert dt.astimezone(CPH_TZ).date() == datetime.date(2026, 3, 24)


def test_scrape_detail_no_time_falls_back_to_midnight():
    html = """
    <html><body>
      <div class="section-tag">Untimed Event</div>
      <div class="event-info">
        <div data-compare-dates="true" data-start="24.3.26"></div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail("https://www.hautscene.dk/en/events/x", session)
    assert result is not None
    dt = datetime.datetime.fromisoformat(result["start_datetime"])
    # Midnight CPH (UTC+1 in March) = 23:00 UTC previous day
    assert dt.minute == 0


def test_scrape_detail_untimed_residency_spans_its_dates():
    """A run with no time and no worksharing ends at the midnight after it."""
    html = """
    <html><body>
      <div class="section-tag">IN DEPTH: The future is ours</div>
      <div class="event-info">
        <div class="info-row">
          <div class="row-title">Time</div>
          <div class="size-medium"></div>
        </div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail(
        "https://www.hautscene.dk/en/events/in-depth-fremtiden-er-vores",
        session,
        listing_start_date="January 4, 2027",
        listing_end_date="January 30, 2027",
    )
    assert result is not None
    start = datetime.datetime.fromisoformat(result["start_datetime"]).astimezone(CPH_TZ)
    end = datetime.datetime.fromisoformat(result["end_datetime"]).astimezone(CPH_TZ)
    assert start == datetime.datetime(2027, 1, 4, 0, 0, tzinfo=CPH_TZ)
    assert end == datetime.datetime(2027, 1, 31, 0, 0, tzinfo=CPH_TZ)
    assert split_days(result) == [result]


def _detail_html_with_dates(*, time: str = "", worksharing: str = "", body: str = ""):
    """A detail page whose date element runs 4-30 January 2027."""
    return f"""
    <html><body>
      <div class="section-tag">IN DEPTH: THE WORK</div>
      <div class="event-info">
        <div class="info-row">
          <div class="row-title">Date</div>
          <div data-compare-dates="true" data-start="4.1.27" data-end="30.1.27"></div>
        </div>
        <div class="info-row">
          <div class="row-title">Worksharing</div>
          <div class="size-medium">{worksharing}</div>
        </div>
        <div class="info-row">
          <div class="row-title">Time</div>
          <div class="size-medium">{time}</div>
        </div>
      </div>
      <div class="section-event-about">
        <div class="body-text-container"><div class="w-richtext">{body}</div></div>
      </div>
    </body></html>
    """


def _scrape_card_with_hidden_end(detail_html: str) -> list[tuple]:
    """Run scrape() for one card that hides its end date (30 January 2027)."""
    listing_html = """
    <html><body><div class="calendar-container">
      <div class="calendar-event-teaser">
        <a href="/en/events/in-depth-the-work">IN DEPTH: THE WORK</a>
        <div class="event-teaser-date" data-compare-dates="true">
          <div>January 4, 2027</div>
          <div class="date-divider w-condition-invisible">-</div>
          <div class="end-date w-condition-invisible">January 30, 2027</div>
        </div>
      </div>
    </div></body></html>
    """
    session = MagicMock()
    session.get.side_effect = [
        MagicMock(text=listing_html),
        MagicMock(text=detail_html),
    ]
    with (
        patch("scrapers.hautscene.make_session", return_value=session),
        patch("scrapers.hautscene.get_crawl_delay", return_value=None),
    ):
        records = scrape(delay=0)

    def local(value: str | None) -> str | None:
        if value is None:
            return None
        dt = datetime.datetime.fromisoformat(value).astimezone(CPH_TZ)
        return dt.strftime("%Y-%m-%d %H:%M")

    return [(local(r["start_datetime"]), local(r["end_datetime"])) for r in records]


def test_scrape_untimed_residency_with_a_hidden_end_spans_its_dates():
    assert _scrape_card_with_hidden_end(_detail_html_with_dates()) == [
        ("2027-01-04 00:00", "2027-01-31 00:00")
    ]


def test_scrape_timed_listing_ignores_the_hidden_end():
    html = _detail_html_with_dates(time="10:00 - 12:00")
    assert _scrape_card_with_hidden_end(html) == [
        ("2027-01-04 10:00", "2027-01-04 12:00")
    ]


def test_scrape_untimed_worksharing_ignores_the_hidden_end():
    html = _detail_html_with_dates(worksharing="28.1.27")
    assert _scrape_card_with_hidden_end(html) == [("2027-01-28 00:00", None)]


def test_scrape_untimed_course_with_a_hidden_end_still_splits():
    html = _detail_html_with_dates(
        body="<p>Sessions: 4 January 2027, 16 January 2027 and 30 January 2027.</p>"
    )
    assert _scrape_card_with_hidden_end(html) == [
        ("2027-01-04 00:00", None),
        ("2027-01-16 00:00", None),
        ("2027-01-30 00:00", None),
    ]


def test_scrape_detail_untimed_short_run_is_not_split_into_days():
    html = """
    <html><body>
      <div class="section-tag">Weekend lab</div>
      <div class="event-info"></div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail(
        "https://www.hautscene.dk/en/events/x",
        session,
        listing_start_date="March 6, 2027",
        listing_end_date="March 7, 2027",
    )
    assert result is not None
    end = datetime.datetime.fromisoformat(result["end_datetime"]).astimezone(CPH_TZ)
    assert end == datetime.datetime(2027, 3, 8, 0, 0, tzinfo=CPH_TZ)
    assert split_days(result) == [result]


def test_split_sessions_of_an_untimed_span_have_no_end():
    record = {
        "start_datetime": combine_dt(
            datetime.date(2027, 1, 4), datetime.time(0, 0)
        ).isoformat(),
        "end_datetime": combine_dt(
            datetime.date(2027, 1, 12), datetime.time(0, 0)
        ).isoformat(),
        "description": "Sessions on 4 January 2027 and 11 January 2027.",
    }
    records = split_sessions(record, datetime.date(2027, 1, 11))
    assert len(records) == 2
    assert all(r["end_datetime"] is None for r in records)


def test_scrape_detail_bad_time_falls_back_to_midnight():
    html = """
    <html><body>
      <div class="section-tag">Bad Time Event</div>
      <div class="event-info">
        <div data-compare-dates="true" data-start="24.3.26"></div>
        <div class="info-row">
          <div class="row-title">Time</div>
          <div class="size-medium">not-a-time</div>
        </div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail("https://www.hautscene.dk/en/events/x", session)
    assert result is not None  # falls back gracefully


def test_scrape_detail_free_event():
    html = """
    <html><body>
      <div class="section-tag">Free Show</div>
      <div class="event-info">
        <div data-compare-dates="true" data-start="24.3.26"></div>
      </div>
      <div class="booking-info">
        <div class="w-richtext"><p>Free admission — no booking required.</p></div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail("https://www.hautscene.dk/en/events/free", session)
    assert result is not None
    assert result["is_free"] is True


def test_scrape_detail_free_reads_the_visible_booking_text():
    # Webflow keeps an empty, hidden richtext for the unused CMS field ahead of
    # the one that is shown.
    html = """
    <html><body>
      <div class="section-tag">Worksharing</div>
      <div class="event-info">
        <div data-compare-dates="true" data-start="24.3.26"></div>
      </div>
      <div class="booking-info">
        <div class="rich-text-block-2 w-condition-invisible w-richtext"></div>
        <div class="rich-text-block w-richtext">
          <p>Participation is <strong>FREE</strong>, but please reserve a ticket.</p>
        </div>
        <a class="link-button-cta" href="https://billetto.dk/e/x">Book ticket</a>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail("https://www.hautscene.dk/en/events/free", session)
    assert result is not None
    assert result["is_free"] is True
    assert result["price_note"] == (
        "Participation is FREE, but please reserve a ticket."
    )


def test_scrape_detail_danish_gratis_is_free():
    html = """
    <html><body>
      <div class="section-tag">Rene penge</div>
      <div class="event-info">
        <div data-compare-dates="true" data-start="24.3.26"></div>
      </div>
      <div class="booking-info">
        <div class="w-richtext"><p>Antal pladser: 20 – gratis adgang.</p></div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail("https://www.hautscene.dk/en/events/rene", session)
    assert result is not None
    assert result["is_free"] is True


def test_scrape_detail_free_for_members_is_not_free():
    html = """
    <html><body>
      <div class="section-tag">Show</div>
      <div class="event-info">
        <div data-compare-dates="true" data-start="24.3.26"></div>
      </div>
      <div class="booking-info">
        <div class="w-richtext"><p>Tickets 120 DKK, free for members.</p></div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail("https://www.hautscene.dk/en/events/show", session)
    assert result is not None
    assert result["is_free"] is False


def test_scrape_detail_paid_event():
    html = """
    <html><body>
      <div class="section-tag">Paid Show</div>
      <div class="event-info">
        <div data-compare-dates="true" data-start="24.3.26"></div>
      </div>
      <div class="booking-info">
        <div class="w-richtext"><p>Tickets: 150 DKK</p></div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail("https://www.hautscene.dk/en/events/paid", session)
    assert result is not None
    assert result["is_free"] is False
    assert "150 DKK" in result["price_note"]


def test_scrape_detail_category_from_tag():
    html = """
    <html><body>
      <div class="section-tag">Workshop</div>
      <div class="event-info">
        <div data-compare-dates="true" data-start="24.3.26"></div>
      </div>
      <div class="event-tags">
        <a class="link-button-tag" href="#">Workshop</a>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail("https://www.hautscene.dk/en/events/ws", session)
    assert result is not None
    assert result["category"] == "workshop"


def test_scrape_detail_image_from_hero():
    html = """
    <html><body>
      <div class="section-tag">Show</div>
      <div class="event-info">
        <div data-compare-dates="true" data-start="24.3.26"></div>
      </div>
      <img class="hero-figure-image" src="https://example.com/hero.jpg">
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail("https://www.hautscene.dk/en/events/show", session)
    assert result is not None
    assert result["image_url"] == "https://example.com/hero.jpg"


def test_scrape_detail_multi_day_event_uses_end_date():
    html = """
    <html><body>
      <div class="section-tag">Long Run</div>
      <div class="event-info">
        <div data-compare-dates="true" data-start="24.3.26" data-end="26.3.26"></div>
        <div class="info-row">
          <div class="row-title">Time</div>
          <div class="size-medium">20:00 - 22:00</div>
        </div>
      </div>
    </body></html>
    """
    session = _mock_session(html)
    result = scrape_detail("https://www.hautscene.dk/en/events/run", session)
    assert result is not None
    # end_datetime should be on 26 March, not 24
    end = datetime.datetime.fromisoformat(result["end_datetime"])
    end_cph = end.astimezone(CPH_TZ)
    assert end_cph.day == 26


# ── Description ───────────────────────────────────────────────────────────────

# Mirrors the structure of hautscene.dk/en/events/in-seed-ulykkesfugl.
_FULL_EVENT_HTML = """
<html><body>
  <section class="section-hero-event">
    <div class="hero-text-content">
      <div class="section-tag">IN SEED: ULYKKESFUGL</div>
      <div class="w-richtext"><p>Is it somewhere between <strong>distortion</strong>?</p></div>
    </div>
    <div class="event-info">
      <div class="info-row"><div class="row-title">DATE</div>
        <div class="size-medium">October 15, 2026</div></div>
      <div class="info-row"><div class="row-title">time</div>
        <div class="size-medium">15:00 – 17:00</div></div>
    </div>
  </section>
  <div class="section-event-research">
    <div class="hero-text-content">
      <div class="section-tag">Den kunstneriske undersøgelse</div>
      <div class="w-richtext"><p>ULYKKESFUGL explores grief.</p></div>
    </div>
    <div class="body-text-container"><div class="w-richtext"><p>The project.</p></div></div>
  </div>
  <div class="section-event-artists">
    <div class="hero-text-content">
      <div class="section-tag">Kunstnerne</div>
      <div class="w-richtext"><p>Each artist works with body and voice.</p></div>
    </div>
    <div class="artists-list">
      <div class="artist-item">
        <div class="size-small-medium text-campton">Sigrid Stigsdatter</div>
        <div class="w-richtext"><p>Sigrid Stigsdatter (b. 1990) is a choreographer.</p></div>
        <a class="link-button-cta" href="https://sigrid.example">Website</a>
      </div>
      <div class="artist-item">
        <div class="size-small-medium text-campton">Helene Ridderberg</div>
        <div class="w-richtext"><p>Helene Ridderberg is a maker.</p></div>
        <a class="link-button-cta w-condition-invisible" href="#">Website</a>
      </div>
    </div>
  </div>
  <div class="section-event-about">
    <div class="hero-text-content-alt">
      <div class="section-tag">Formatet</div>
      <div class="w-richtext"><p>The worksharing concludes a residency.</p></div>
    </div>
    <div class="body-text-container"><div class="w-richtext"><p>Curated by Lili Blum.</p></div></div>
  </div>
</body></html>
"""


def test_scrape_detail_reads_an_en_dash_time_range():
    session = _mock_session(_FULL_EVENT_HTML)
    result = scrape_detail("https://www.hautscene.dk/en/events/x", session)
    assert result is not None
    start = datetime.datetime.fromisoformat(result["start_datetime"]).astimezone(CPH_TZ)
    end = datetime.datetime.fromisoformat(result["end_datetime"]).astimezone(CPH_TZ)
    assert (start.date(), start.time()) == (
        datetime.date(2026, 10, 15),
        datetime.time(15, 0),
    )
    assert end.time() == datetime.time(17, 0)


def test_scrape_detail_description_has_every_section_and_the_bios():
    session = _mock_session(_FULL_EVENT_HTML)
    result = scrape_detail("https://www.hautscene.dk/en/events/x", session)
    assert result is not None
    assert result["description"] == (
        "Is it somewhere between **distortion**?\n\n"
        "## Den kunstneriske undersøgelse\n\n"
        "ULYKKESFUGL explores grief.\n\n"
        "The project.\n\n"
        "## Formatet\n\n"
        "The worksharing concludes a residency.\n\n"
        "Curated by Lili Blum.\n\n"
        "## Kunstnerne\n\n"
        "Each artist works with body and voice.\n\n"
        "**Sigrid Stigsdatter**\n\n"
        "Sigrid Stigsdatter (b. 1990) is a choreographer.\n\n"
        "[Website](https://sigrid.example)\n\n"
        "**Helene Ridderberg**\n\n"
        "Helene Ridderberg is a maker."
    )


def test_scrape_detail_skips_a_hidden_artists_section():
    html = _FULL_EVENT_HTML.replace(
        'class="section-event-artists"',
        'class="section-event-artists w-condition-invisible"',
    )
    result = scrape_detail("https://www.hautscene.dk/en/events/x", _mock_session(html))
    assert result is not None
    assert "Kunstnerne" not in result["description"]
    assert "Sigrid" not in result["description"]


# ── Courses of separate sessions ──────────────────────────────────────────────


def test_text_dates_danish_and_english():
    text = (
        "**23. september 2026: Økonomiske infrastrukturer** – ...\n"
        "**11. november 2026: Opkvalificering**\n"
        "On March 3, 2027 and 4 May 2027 too. Not a date: 31. februar 2027."
    )
    assert text_dates(text) == {
        datetime.date(2026, 9, 23),
        datetime.date(2026, 11, 11),
        datetime.date(2027, 3, 3),
        datetime.date(2027, 5, 4),
    }


# Shape of hautscene.dk/en/events/rene-penge---…: three sessions, the card
# showing only the first date (the end date is hidden), 10.00-12.00.
_COURSE_RECORD = {
    "title": "Rene penge?",
    "description": (
        "Forløbet er to miniseminarer og en workshop.\n\n"
        "**23. september 2026: Økonomiske infrastrukturer** – ...\n\n"
        "**11. november 2026: Opkvalificering** - ...\n\n"
        "**3. marts 2027:  Kunstnerisk praksis.** – ...\n\n"
        "Gode Penge blev stiftet 14. april 2014."
    ),
    "start_datetime": "2026-09-23T08:00:00+00:00",
    "end_datetime": "2026-09-23T10:00:00+00:00",
    "source_url": "https://www.hautscene.dk/en/events/rene-penge",
}


def test_split_sessions_one_record_per_session():
    records = split_sessions(_COURSE_RECORD, datetime.date(2027, 3, 3))
    # Each session at 10.00-12.00 Copenhagen time, across the DST change.
    assert [(r["start_datetime"], r["end_datetime"]) for r in records] == [
        ("2026-09-23T08:00:00+00:00", "2026-09-23T10:00:00+00:00"),
        ("2026-11-11T09:00:00+00:00", "2026-11-11T11:00:00+00:00"),
        ("2027-03-03T09:00:00+00:00", "2027-03-03T11:00:00+00:00"),
    ]
    assert {r["source_url"] for r in records} == {_COURSE_RECORD["source_url"]}
    assert {r["title"] for r in records} == {"Rene penge?"}


def test_split_sessions_without_end_time():
    record = {**_COURSE_RECORD, "end_datetime": None}
    records = split_sessions(record, datetime.date(2027, 3, 3))
    assert len(records) == 3
    assert all(r["end_datetime"] is None for r in records)


@pytest.mark.parametrize(
    "last_date",
    [
        None,  # no hidden end date
        datetime.date(2026, 9, 23),  # hidden end date is the start date
        datetime.date(2027, 4, 1),  # last date not named in the description
    ],
)
def test_split_sessions_leaves_other_listings_alone(last_date):
    assert split_sessions(_COURSE_RECORD, last_date) == [_COURSE_RECORD]


def test_split_sessions_needs_the_first_date_named():
    record = {**_COURSE_RECORD, "start_datetime": "2026-09-22T08:00:00+00:00"}
    assert split_sessions(record, datetime.date(2027, 3, 3)) == [record]


@patch("scrapers.hautscene.time.sleep")
@patch("scrapers.hautscene.get_crawl_delay", return_value=None)
@patch("scrapers.hautscene.make_session")
@patch("scrapers.hautscene.scrape_detail")
@patch("scrapers.hautscene.collect_event_listing_data")
def test_scrape_splits_a_course_by_its_hidden_end_date(
    mock_listing, mock_detail, _session, _delay, _sleep
):
    mock_listing.return_value = [
        {
            "url": _COURSE_RECORD["source_url"],
            "start_date_str": "September 23, 2026",
            "end_date_str": "",
            "hidden_end_date_str": "March 3, 2027",
        }
    ]
    mock_detail.return_value = _COURSE_RECORD
    records = scrape()
    assert [r["start_datetime"][:10] for r in records] == [
        "2026-09-23",
        "2026-11-11",
        "2027-03-03",
    ]


# ── split_days ────────────────────────────────────────────────────────────────

_TWO_DAY_RECORD = {
    "title": "Perspectives On: Moving Archives",
    "start_datetime": "2026-11-12T09:00:00+00:00",
    "end_datetime": "2026-11-13T15:00:00+00:00",
    "source_url": "https://www.hautscene.dk/en/events/perspectives-on-moving-archives",
}


def test_split_days_one_record_per_day():
    records = split_days(_TWO_DAY_RECORD)
    assert [(r["start_datetime"], r["end_datetime"]) for r in records] == [
        ("2026-11-12T09:00:00+00:00", "2026-11-12T15:00:00+00:00"),
        ("2026-11-13T09:00:00+00:00", "2026-11-13T15:00:00+00:00"),
    ]
    assert {r["source_url"] for r in records} == {_TWO_DAY_RECORD["source_url"]}


@pytest.mark.parametrize(
    "overrides",
    [
        {"end_datetime": None},
        {"end_datetime": "2026-11-12T15:00:00+00:00"},  # same day
        {"end_datetime": "2026-11-19T15:00:00+00:00"},  # 8 days: too long
    ],
)
def test_split_days_leaves_other_records_alone(overrides):
    record = {**_TWO_DAY_RECORD, **overrides}
    assert split_days(record) == [record]


def test_split_days_allows_a_week():
    record = {**_TWO_DAY_RECORD, "end_datetime": "2026-11-18T15:00:00+00:00"}
    assert len(split_days(record)) == 7


@patch("scrapers.hautscene.time.sleep")
@patch("scrapers.hautscene.get_crawl_delay", return_value=None)
@patch("scrapers.hautscene.make_session")
@patch("scrapers.hautscene.scrape_detail")
@patch("scrapers.hautscene.collect_event_listing_data")
def test_scrape_splits_a_two_day_event(
    mock_listing, mock_detail, _session, _delay, _sleep
):
    mock_listing.return_value = [
        {
            "url": _TWO_DAY_RECORD["source_url"],
            "start_date_str": "November 12, 2026",
            "end_date_str": "November 13, 2026",
            "hidden_end_date_str": "",
        }
    ]
    mock_detail.return_value = {**_TWO_DAY_RECORD, "description": ""}
    records = scrape()
    assert [r["start_datetime"][:10] for r in records] == ["2026-11-12", "2026-11-13"]
