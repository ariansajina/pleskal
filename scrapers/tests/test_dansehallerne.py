"""Unit tests for scrapers/dansehallerne.py helper functions."""

from __future__ import annotations

import datetime
import zoneinfo
from unittest.mock import MagicMock

import pytest
import requests
from bs4 import BeautifulSoup

from scrapers.dansehallerne import (
    collect_event_urls,
    map_category,
    parse_date_string,
    parse_description,
    parse_duration,
    parse_image_url,
    parse_meta_table,
    parse_venue_address,
    scrape_detail,
)

CPH_TZ = zoneinfo.ZoneInfo("Europe/Copenhagen")


def _dt(year, month, day, hour, minute):
    return datetime.datetime(year, month, day, hour, minute, tzinfo=CPH_TZ).astimezone(
        datetime.UTC
    )


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


# ── parse_date_string ─────────────────────────────────────────────────────────


def test_single_date():
    result = parse_date_string("1.5.2026, 18:00")
    assert result == [(_dt(2026, 5, 1, 18, 0), None)]


def test_day_range():
    result = parse_date_string("1.-3.5.2026, 18:00")
    assert result == [
        (_dt(2026, 5, 1, 18, 0), None),
        (_dt(2026, 5, 2, 18, 0), None),
        (_dt(2026, 5, 3, 18, 0), None),
    ]


def test_two_ranges():
    result = parse_date_string("1.–3.5 + 8.–10.5.2026, 18:00")
    assert len(result) == 6
    assert result[0] == (_dt(2026, 5, 1, 18, 0), None)
    assert result[2] == (_dt(2026, 5, 3, 18, 0), None)
    assert result[3] == (_dt(2026, 5, 8, 18, 0), None)
    assert result[5] == (_dt(2026, 5, 10, 18, 0), None)


def test_unicode_dash():
    result_unicode = parse_date_string("1.\u20133.5.2026, 18:00")
    result_hyphen = parse_date_string("1.-3.5.2026, 18:00")
    assert result_unicode == result_hyphen


def test_invalid_returns_empty():
    assert parse_date_string("not a date") == []


def test_missing_time_gives_midnight_placeholder():
    assert parse_date_string("1.5.2026") == [(_dt(2026, 5, 1, 0, 0), None)]


@pytest.mark.parametrize(
    ("date_str", "days"),
    [
        # HIDDEN REALMS: overlapping ranges, each day listed once
        (
            "14.4 + 14.\u201315.4 + 15.\u201316.4 + 16.\u201317.4 + 17.\u201318.4 + 18.4.2027",
            [14, 15, 16, 17, 18],
        ),
        ("26.4 + 28.\u201330.4.2027", [26, 28, 29, 30]),
        ("18.\u201321.2.2027", [18, 19, 20, 21]),
    ],
)
def test_untimed_date_lines_give_one_placeholder_per_day(date_str, days):
    result = parse_date_string(date_str)
    local = [start.astimezone(CPH_TZ) for start, _ in result]
    assert [d.day for d in local] == days
    assert all((d.hour, d.minute) == (0, 0) for d in local)
    assert all(end is None for _, end in result)


def test_missing_year_returns_empty():
    assert parse_date_string("1.5, 18:00") == []


def test_segment_missing_month_returns_empty():
    # Segment has no trailing .month
    assert parse_date_string("15.2026, 18:00") == []


def test_unparseable_day_segment_returns_empty():
    # Day part is neither a single day nor a range
    assert parse_date_string("abc.5.2026, 18:00") == []


def test_slot_list_yields_every_performance():
    # Events with several performances list each one in full, space-separated,
    # including several slots on the same day.
    result = parse_date_string(
        "30.9.2026, 18:00 30.9.2026, 18:30 2.10.2026, 18:00 3.10.2026, 17:00"
    )
    assert [start for start, _ in result] == [
        _dt(2026, 9, 30, 18, 0),
        _dt(2026, 9, 30, 18, 30),
        _dt(2026, 10, 2, 18, 0),
        _dt(2026, 10, 3, 17, 0),
    ]


def test_slot_list_skips_impossible_dates():
    result = parse_date_string("31.9.2026, 18:00 1.10.2026, 18:00")
    assert [start for start, _ in result] == [_dt(2026, 10, 1, 18, 0)]


# ── parse_duration ────────────────────────────────────────────────────────────


def test_parse_duration_formats():
    assert parse_duration("2 hours") == datetime.timedelta(hours=2)
    assert parse_duration("45 minutes") == datetime.timedelta(minutes=45)
    assert parse_duration("1 hour 30 minutes") == datetime.timedelta(minutes=90)
    assert parse_duration("approx. 70 min") == datetime.timedelta(minutes=70)
    assert parse_duration("") is None
    assert parse_duration("varies") is None


# ── parse_meta_table ──────────────────────────────────────────────────────────


def test_parse_meta_table_basic():
    html = """
    <section class="event-meta-infos">
      <div class="meta-info table">
        <div class="row">
          <div class="key">Title:</div>
          <div class="value">My Event</div>
        </div>
        <div class="row">
          <div class="key">Date</div>
          <div class="value">1.5.2026, 18:00</div>
        </div>
      </div>
    </section>
    """
    meta = parse_meta_table(_soup(html))
    assert meta["title"] == "My Event"
    assert meta["date"] == "1.5.2026, 18:00"


def test_parse_meta_table_skips_add_to_calendar():
    html = """
    <section class="event-meta-infos">
      <div class="meta-info table">
        <div class="row">
          <div class="key">Add to calendar</div>
          <div class="value">ICS</div>
        </div>
        <div class="row">
          <div class="key">Type</div>
          <div class="value">Workshop</div>
        </div>
      </div>
    </section>
    """
    meta = parse_meta_table(_soup(html))
    assert "add to calendar" not in meta
    assert meta["type"] == "Workshop"


def test_parse_meta_table_skips_rows_without_key_or_value():
    html = """
    <section class="event-meta-infos">
      <div class="meta-info table">
        <div class="row"><div class="key">Only key</div></div>
        <div class="row"><div class="value">Only value</div></div>
        <div class="row">
          <div class="key">Good</div>
          <div class="value">Row</div>
        </div>
      </div>
    </section>
    """
    meta = parse_meta_table(_soup(html))
    assert list(meta.keys()) == ["good"]


def test_parse_meta_table_empty():
    assert parse_meta_table(_soup("<html></html>")) == {}


# ── parse_description ─────────────────────────────────────────────────────────


def test_parse_description_returns_markdown():
    html = '<div id="event-entry-content"><p>Hello <strong>world</strong></p></div>'
    result = parse_description(_soup(html))
    assert "**world**" in result


def test_parse_description_missing_returns_empty():
    assert parse_description(_soup("<html></html>")) == ""


# ── parse_image_url ───────────────────────────────────────────────────────────


def test_parse_image_url_uses_srcset_largest():
    html = """
    <figure class="post-thumbnail">
      <img srcset="small.jpg 400w, large.jpg 1200w, medium.jpg 800w" src="fallback.jpg">
    </figure>
    """
    assert parse_image_url(_soup(html)) == "large.jpg"


def test_parse_image_url_falls_back_to_src():
    html = """
    <figure class="post-thumbnail">
      <img src="image.jpg">
    </figure>
    """
    assert parse_image_url(_soup(html)) == "image.jpg"


def test_parse_image_url_no_figure_returns_empty():
    assert parse_image_url(_soup("<html></html>")) == ""


def test_parse_image_url_figure_no_img_returns_empty():
    html = '<figure class="post-thumbnail"></figure>'
    assert parse_image_url(_soup(html)) == ""


def test_parse_image_url_invalid_srcset_falls_back_to_src():
    # srcset entries without width descriptor are skipped; falls back to src
    html = """
    <figure class="post-thumbnail">
      <img srcset="bad-entry" src="fallback.jpg">
    </figure>
    """
    assert parse_image_url(_soup(html)) == "fallback.jpg"


# ── map_category ──────────────────────────────────────────────────────────────


def test_map_category_known():
    assert map_category("Performance") == "performance"
    assert map_category("WORKSHOP") == "workshop"
    assert map_category("open practice") == "openpractice"
    assert map_category("ipaf performance") == "performance"


def test_map_category_unknown_defaults_to_other():
    assert map_category("unknown") == "other"
    assert map_category("") == "other"


def test_map_category_comma_separated_picks_known_type():
    # "Graduation Performance, Performance" → "performance"
    assert map_category("Graduation Performance, Performance") == "performance"
    # "Openings, Performance" → "performance"
    assert map_category("Openings, Performance") == "performance"


def test_map_category_comma_separated_other_wins_over_performance():
    # "Children & Family, Performance" → "other" (children's content stays "other")
    assert map_category("Children & Family, Performance") == "other"
    assert map_category("Performance, Children & Family") == "other"


# ── parse_venue_address ───────────────────────────────────────────────────────


def test_parse_venue_address_full():
    raw = "Dansehallerne, Franciska Clausens Plads 27, 1799 Copenhagen V View map Hide map"
    name, address = parse_venue_address(raw)
    assert name == "Dansehallerne"
    assert "Franciska Clausens Plads 27" in address
    assert "View map" not in address


def test_parse_venue_address_danish_city_name_normalised():
    raw = "Franciska Clausens Plads 27, 1799 København V"
    _, address = parse_venue_address(raw)
    assert "Copenhagen" in address
    assert "København" not in address


def test_parse_venue_address_no_street_uses_default():
    _, address = parse_venue_address("Studio 4")
    assert address == "Franciska Clausens Plads 27, 1799 Copenhagen V"


def test_parse_venue_address_always_returns_dansehallerne():
    name, _ = parse_venue_address("Blackboxen, Dansehallerne")
    assert name == "Dansehallerne"


# ── scrape_detail ─────────────────────────────────────────────────────────────

_MINIMAL_META_HTML = """
<html><body>
  <section class="event-meta-infos">
    <div class="meta-info table">
      <div class="row"><div class="key">Title</div><div class="value">Dance Show</div></div>
      <div class="row"><div class="key">Date</div><div class="value">1.6.2026, 20:00</div></div>
      <div class="row"><div class="key">Venue</div><div class="value">Studio 4</div></div>
    </div>
  </section>
</body></html>
"""


def _mock_session(html: str) -> MagicMock:
    session = MagicMock()
    resp = MagicMock()
    resp.text = html
    resp.raise_for_status.return_value = None
    session.get.return_value = resp
    return session


def test_scrape_detail_returns_records():
    session = _mock_session(_MINIMAL_META_HTML)
    results = scrape_detail(
        "https://dansehallerne.dk/en/public-program/performance/1/", session
    )
    assert len(results) == 1
    assert results[0]["title"] == "Dance Show"
    assert results[0]["external_source"] == "dansehallerne"
    assert results[0]["is_wheelchair_accessible"] is True


def test_scrape_detail_untimed_dates_get_placeholders_without_end():
    html = _MINIMAL_META_HTML.replace(
        "1.6.2026, 20:00", "14.4 + 14.\u201315.4.2027"
    ).replace(
        '<div class="row"><div class="key">Venue</div>',
        '<div class="row"><div class="key">Duration</div>'
        '<div class="value">1 hour</div></div>'
        '<div class="row"><div class="key">Venue</div>',
    )
    results = scrape_detail(
        "https://dansehallerne.dk/en/2026/11/26/hidden-realms/", _mock_session(html)
    )
    assert [r["start_datetime"] for r in results] == [
        _dt(2027, 4, 14, 0, 0).isoformat(),
        _dt(2027, 4, 15, 0, 0).isoformat(),
    ]
    assert all(r["end_datetime"] is None for r in results)


def test_scrape_detail_timed_dates_keep_duration_end():
    html = _MINIMAL_META_HTML.replace(
        '<div class="row"><div class="key">Venue</div>',
        '<div class="row"><div class="key">Duration</div>'
        '<div class="value">1 hour</div></div>'
        '<div class="row"><div class="key">Venue</div>',
    )
    results = scrape_detail(
        "https://dansehallerne.dk/en/public-program/performance/1/",
        _mock_session(html),
    )
    assert results[0]["end_datetime"] == _dt(2026, 6, 1, 21, 0).isoformat()


def test_scrape_detail_http_error_returns_empty():
    session = MagicMock()
    session.get.return_value.raise_for_status.side_effect = requests.HTTPError("404")
    assert (
        scrape_detail("https://dansehallerne.dk/en/public-program/x/1/", session) == []
    )


def test_scrape_detail_no_meta_returns_empty():
    session = _mock_session("<html><body><p>No meta here</p></body></html>")
    assert (
        scrape_detail("https://dansehallerne.dk/en/public-program/x/1/", session) == []
    )


def test_scrape_detail_no_title_returns_empty():
    html = """
    <html><body>
      <section class="event-meta-infos">
        <div class="meta-info table">
          <div class="row"><div class="key">Date</div><div class="value">1.6.2026, 20:00</div></div>
        </div>
      </section>
    </body></html>
    """
    session = _mock_session(html)
    assert (
        scrape_detail("https://dansehallerne.dk/en/public-program/x/1/", session) == []
    )


def test_scrape_detail_no_date_returns_empty():
    html = """
    <html><body>
      <section class="event-meta-infos">
        <div class="meta-info table">
          <div class="row"><div class="key">Title</div><div class="value">Dance Show</div></div>
        </div>
      </section>
    </body></html>
    """
    session = _mock_session(html)
    assert (
        scrape_detail("https://dansehallerne.dk/en/public-program/x/1/", session) == []
    )


def test_scrape_detail_free_admission_in_description():
    html = """
    <html><body>
      <section class="event-meta-infos">
        <div class="meta-info table">
          <div class="row"><div class="key">Title</div><div class="value">Free Show</div></div>
          <div class="row"><div class="key">Date</div><div class="value">1.6.2026, 20:00</div></div>
        </div>
      </section>
      <div id="event-entry-content"><p>Free admission to all events.</p></div>
    </body></html>
    """
    session = _mock_session(html)
    results = scrape_detail("https://dansehallerne.dk/en/public-program/x/1/", session)
    assert results[0]["is_free"] is True
    assert results[0]["price_note"] == "Free admission"


def test_scrape_detail_pay_what_you_can():
    html = """
    <html><body>
      <section class="event-meta-infos">
        <div class="meta-info table">
          <div class="row"><div class="key">Title</div><div class="value">Show</div></div>
          <div class="row"><div class="key">Date</div><div class="value">1.6.2026, 20:00</div></div>
        </div>
      </section>
      <div id="event-entry-content"><p>Pay what you can at the door.</p></div>
    </body></html>
    """
    session = _mock_session(html)
    results = scrape_detail("https://dansehallerne.dk/en/public-program/x/1/", session)
    assert results[0]["is_free"] is False
    assert "sliding scale" in results[0]["price_note"]


def test_scrape_detail_ticket_button_means_not_free():
    html = """
    <html><body>
      <section class="event-meta-infos">
        <div class="meta-info table">
          <div class="row"><div class="key">Title</div><div class="value">Ticketed Show</div></div>
          <div class="row"><div class="key">Date</div><div class="value">1.6.2026, 20:00</div></div>
        </div>
        <button class="basm_select">Buy tickets</button>
      </section>
    </body></html>
    """
    session = _mock_session(html)
    results = scrape_detail("https://dansehallerne.dk/en/public-program/x/1/", session)
    assert results[0]["is_free"] is False


def test_scrape_detail_ics_button_timestamps():
    import calendar

    # Use timestamps well in the future
    start_ts = calendar.timegm(datetime.date(2030, 6, 1).timetuple())
    end_ts = start_ts + 7200
    html = f"""
    <html><body>
      <section class="event-meta-infos">
        <div class="meta-info table">
          <div class="row"><div class="key">Title</div><div class="value">Show</div></div>
          <div class="row"><div class="key">Date</div><div class="value">1.6.2030, 20:00</div></div>
        </div>
      </section>
      <button class="js-download" data-start="{start_ts}" data-end="{end_ts}">ICS</button>
    </body></html>
    """
    session = _mock_session(html)
    results = scrape_detail("https://dansehallerne.dk/en/public-program/x/1/", session)
    assert len(results) == 1
    assert results[0]["end_datetime"] is not None


def test_scrape_detail_uses_artist_field_when_no_title():
    html = """
    <html><body>
      <section class="event-meta-infos">
        <div class="meta-info table">
          <div class="row"><div class="key">Artist</div><div class="value">The Band</div></div>
          <div class="row"><div class="key">Date</div><div class="value">1.6.2026, 20:00</div></div>
        </div>
      </section>
    </body></html>
    """
    session = _mock_session(html)
    results = scrape_detail("https://dansehallerne.dk/en/public-program/x/1/", session)
    assert results[0]["title"] == "The Band"


def test_scrape_detail_duration_sets_end_time():
    html = """
    <html><body>
      <section class="event-meta-infos">
        <div class="meta-info table">
          <div class="row"><div class="key">Title</div><div class="value">Show</div></div>
          <div class="row"><div class="key">Date</div><div class="value">1.6.2026, 20:00</div></div>
          <div class="row"><div class="key">Duration</div><div class="value">2 hours</div></div>
        </div>
      </section>
    </body></html>
    """
    session = _mock_session(html)
    results = scrape_detail("https://dansehallerne.dk/en/public-program/x/1/", session)
    assert results[0]["end_datetime"] is not None


def test_scrape_detail_slot_list_without_ics_buttons():
    # With no ICS buttons every slot comes from the meta Date row, with the end
    # derived from a minutes-only Duration.
    html = """
    <html><body>
      <section class="event-meta-infos">
        <div class="meta-info table">
          <div class="row"><div class="key">Title</div><div class="value">Show</div></div>
          <div class="row"><div class="key">Date</div><div class="value">30.9.2026, 18:00 30.9.2026, 18:30</div></div>
          <div class="row"><div class="key">Duration</div><div class="value">30 minutes</div></div>
        </div>
      </section>
    </body></html>
    """
    session = _mock_session(html)
    results = scrape_detail("https://dansehallerne.dk/en/2026/06/24/show/", session)
    assert [(r["start_datetime"], r["end_datetime"]) for r in results] == [
        (_dt(2026, 9, 30, 18, 0).isoformat(), _dt(2026, 9, 30, 18, 30).isoformat()),
        (_dt(2026, 9, 30, 18, 30).isoformat(), _dt(2026, 9, 30, 19, 0).isoformat()),
    ]


# ── collect_event_urls ────────────────────────────────────────────────────────


def test_collect_event_urls_extracts_event_permalinks():
    html = """
    <html><body>
      <a href="/en/2026/04/27/blackmilk/">Event 1</a>
      <a href="https://dansehallerne.dk/en/2026/07/03/hang-time/">Event 2</a>
      <a href="/en/public-program/openings-2026/">Series landing page</a>
      <a href="/en/about/">Not an event</a>
      <a href="/en/public-program/performance/23486/">Retired ID route</a>
    </body></html>
    """
    session = _mock_session(html)
    urls = collect_event_urls(session)
    assert urls == [
        "https://dansehallerne.dk/en/2026/04/27/blackmilk/",
        "https://dansehallerne.dk/en/2026/07/03/hang-time/",
    ]


def test_collect_event_urls_reads_the_public_programme_listing():
    # The listing crawled is what separates this scraper from the workshops
    # one, so it must fetch /en/public-program/.
    session = _mock_session("<html><body></body></html>")
    collect_event_urls(session)
    assert (
        session.get.call_args.args[0] == "https://dansehallerne.dk/en/public-program/"
    )


def test_collect_event_urls_accepts_danish_permalinks():
    html = '<html><body><a href="/da/2026/04/27/blackmilk/">Event</a></body></html>'
    session = _mock_session(html)
    assert collect_event_urls(session) == [
        "https://dansehallerne.dk/da/2026/04/27/blackmilk/"
    ]


def test_collect_event_urls_ignores_other_hosts():
    # A social/share link whose path mimics a permalink must not be crawled.
    html = """
    <html><body>
      <a href="https://example.com/en/2026/04/27/blackmilk/">Elsewhere</a>
    </body></html>
    """
    session = _mock_session(html)
    assert collect_event_urls(session) == []


def test_collect_event_urls_strips_query_and_fragment():
    # Two links to one event must not become two source_urls.
    html = """
    <html><body>
      <a href="/en/2026/04/27/blackmilk/?utm_source=list">Tracked</a>
      <a href="/en/2026/04/27/blackmilk/#tickets">Anchored</a>
    </body></html>
    """
    session = _mock_session(html)
    assert collect_event_urls(session) == [
        "https://dansehallerne.dk/en/2026/04/27/blackmilk/"
    ]


def test_collect_event_urls_deduplicates():
    html = """
    <html><body>
      <a href="/en/2026/04/27/blackmilk/">First</a>
      <a href="/en/2026/04/27/blackmilk/">Duplicate</a>
    </body></html>
    """
    session = _mock_session(html)
    assert len(collect_event_urls(session)) == 1


def test_collect_event_urls_resolves_document_relative_hrefs():
    html = '<html><body><a href="../2026/04/27/blackmilk/">Event</a></body></html>'
    session = _mock_session(html)
    assert collect_event_urls(session) == [
        "https://dansehallerne.dk/en/2026/04/27/blackmilk/"
    ]
