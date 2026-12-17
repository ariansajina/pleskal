"""Unit tests for scrapers/warehouse9.py helper functions."""

import datetime
from unittest.mock import MagicMock

import pytest

from scrapers.warehouse9 import (
    API_URL,
    LOOKBACK_DAYS,
    APIUnavailable,
    _determine_category,
    _extract_image_url,
    _format_description,
    _is_free,
    _split_location,
    _to_utc,
    build_record,
    fetch_events,
    is_upcoming,
)

# ── Fixtures ──────────────────────────────────────────────────────────────────

FUTURE = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=30)
PAST = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=30)

_WAREHOUSE9_VENUE = {
    "venue": "Warehouse9",
    "address": "Rosenlunds Allé 5, Baghuset",
    "city": "Copenhagen",
    "zip": "2720",
    "country": "Denmark",
}


def _api_event(
    *,
    title: str = "Work presentation: Tender Routes",
    start: str | None = None,
    end: str | None = None,
    all_day: bool = False,
    timezone: str = "Europe/Copenhagen",
    url: str = "https://warehouse9.dk/event/tender-routes/",
    venue: dict | list | None = None,
    description: str = "<p>Entrance: Free, with sign-up</p>",
    cost: str = "",
    image: str | None = "https://warehouse9.dk/wp-content/uploads/x.png",
) -> dict:
    """Build one event as The Events Calendar REST API returns it.

    Times are local wall-clock strings ("YYYY-MM-DD HH:MM:SS") in ``timezone``;
    ``venue`` is an object, or an empty list when the event has none; ``image``
    is an object, or False without one.
    """
    if start is None:
        start = FUTURE.strftime("%Y-%m-%d 19:00:00")
    if end is None:
        end = start[:11] + "20:00:00"
    return {
        "id": 4427,
        "url": url,
        "title": title,
        "description": description,
        "all_day": all_day,
        "start_date": start,
        "end_date": end,
        "timezone": timezone,
        "cost": cost,
        "venue": _WAREHOUSE9_VENUE if venue is None else venue,
        "image": {"url": image, "extension": "png"} if image else False,
    }


# ── _to_utc / times ───────────────────────────────────────────────────────────


def test_to_utc_converts_cph_datetime():
    naive = datetime.datetime(2026, 6, 4, 17, 0)  # interpreted as CPH (CEST, +2)
    result = _to_utc(naive)
    assert result.tzinfo == datetime.UTC
    assert result == datetime.datetime(2026, 6, 4, 15, 0, tzinfo=datetime.UTC)


def test_zoned_start_is_read_as_copenhagen_wall_clock():
    # The Qspace series is saved as Europe/London, but the site shows (and the
    # copy says) 18:30 Copenhagen time.
    record = build_record(
        _api_event(
            title="Get Weird With Wrestling &#8211; Qspace",
            start="2026-10-01 18:30:00",
            end="2026-10-01 20:30:00",
            timezone="Europe/London",
            url="https://warehouse9.dk/event/get-weird-with-wrestling/2026-10-01/",
        )
    )
    assert record is not None
    assert record["start_datetime"] == "2026-10-01T16:30:00+00:00"
    assert record["end_datetime"] == "2026-10-01T18:30:00+00:00"
    # Per-date URL kept; scraped_series_key drops the date.
    assert record["source_url"].endswith("/2026-10-01/")


def test_explicit_utc_start_is_kept():
    record = build_record(
        _api_event(
            start="2026-10-01 16:30:00", end="2026-10-01 18:00:00", timezone="UTC"
        )
    )
    assert record is not None
    assert record["start_datetime"] == "2026-10-01T16:30:00+00:00"


def test_all_day_event_ends_at_the_midnight_after_its_last_day():
    # Animated Sickwalker: the API ends an all-day event at 23:59:59.
    record = build_record(
        _api_event(
            start="2026-12-14 00:00:00",
            end="2026-12-27 23:59:59",
            all_day=True,
            timezone="Europe/London",
        )
    )
    assert record is not None
    assert record["start_datetime"] == "2026-12-13T23:00:00+00:00"
    assert record["end_datetime"] == "2026-12-27T23:00:00+00:00"


def test_to_utc_handles_bare_date():
    result = _to_utc(datetime.date(2026, 6, 4))  # midnight CPH → 22:00 prev day UTC
    assert result == datetime.datetime(2026, 6, 3, 22, 0, tzinfo=datetime.UTC)


# ── _format_description ───────────────────────────────────────────────────────


def test_format_description_converts_html_paragraphs():
    result = _format_description(
        '<p><span style="font-weight: 400;">Line one</span></p>\n<p>Line two</p>'
    )
    assert result == "Line one\n\nLine two"


def test_format_description_drops_blank_lines():
    result = _format_description("<p>First</p>\n<p>&nbsp;</p>\n\n<p>Second</p>")
    assert result == "First\n\nSecond"


def test_format_description_keeps_line_break_in_bold_heading():
    # QUEERMASH: "<b>WHERE</b><b><br /></b>" then the address.
    result = _format_description(
        "<p><b>WHERE</b><b><br />\n</b><span>Warehouse9, Rosenlunds Allé 5</span></p>"
    )
    assert result == "**WHERE**  \nWarehouse9, Rosenlunds Allé 5"


def test_format_description_empty():
    assert _format_description("") == ""


# ── _split_location ───────────────────────────────────────────────────────────


def test_split_location_name_and_address():
    name, address = _split_location("Warehouse9, Rosenlunds Allé 5, Copenhagen")
    assert name == "Warehouse9"
    assert address == "Rosenlunds Allé 5"


def test_split_location_drops_city_postcode_country():
    name, address = _split_location(
        "Warehouse9, Rosenlunds Allé 5, Copenhagen, 2720, Denmark"
    )
    assert name == "Warehouse9"
    assert address == "Rosenlunds Allé 5"


def test_split_location_empty_falls_back_to_venue_name():
    name, address = _split_location("")
    assert name == "Warehouse9"
    assert address == ""


# ── _determine_category ───────────────────────────────────────────────────────


def test_category_default_is_performance():
    assert _determine_category("Solstice Walk", "A poetic walk") == "performance"


def test_category_work_presentation_is_worksharing():
    assert _determine_category("Work presentation: X", "") == "worksharing"


def test_category_party_is_social():
    assert _determine_category("Summer Party", "") == "social"


def test_category_open_stage_is_performance_despite_workshop_copy():
    assert (
        _determine_category(
            "QUEERMASH X OPEN STAGE", "Sign up for the workshop before the show."
        )
        == "performance"
    )


def test_category_residency_title_is_other():
    assert (
        _determine_category("Animated Sickwalker - Qlab artistic development", "")
        == "other"
    )


def test_category_workshop_copy_beats_residency_mention():
    assert (
        _determine_category(
            "Daydream Dialogues", "Workshops led by our residency artist."
        )
        == "workshop"
    )


def test_category_title_beats_body_keyword():
    # A stray "workshop" in the body must not override the "party" title.
    assert _determine_category("Summer Party", "We also run a workshop") == "social"


def test_category_showing_as_a_verb_is_not_worksharing():
    description = "We build community by showing each other respect and kindness."
    assert _determine_category("Queer singing group", description) == "performance"


def test_category_open_showing_is_worksharing():
    assert _determine_category("Lab days", "Ends with an open showing.") == (
        "worksharing"
    )


# ── _is_free ──────────────────────────────────────────────────────────────────


def test_is_free_true_when_text_says_free():
    assert _is_free("X", "Entrance: Free, with sign-up") is True


def test_is_free_false_otherwise():
    assert _is_free("X", "Tickets 120 DKK") is False


def test_is_free_ignores_the_access_note():
    # Every event ends with this note; it is about step-free access.
    description = (
        "A wrestling workshop.\n\nAccess Information\n\nWarehouse9 has level "
        "free entrance to the space and a gender neutral accessible toilet."
    )
    assert _is_free("Get Weird With Wrestling", description) is False


def test_is_free_ignores_feel_free():
    description = (
        "Two ticket options, please feel free to choose the one that suits you."
    )
    assert _is_free("Open Stage", description) is False


def test_is_free_reads_free_workshops():
    assert _is_free("X", "How much does it cost? The workshops are free.") is True


# ── _extract_image_url ────────────────────────────────────────────────────────


def test_extract_image_url():
    event = _api_event(image="https://warehouse9.dk/wp-content/uploads/p.png")
    assert _extract_image_url(event) == "https://warehouse9.dk/wp-content/uploads/p.png"


def test_extract_image_url_missing():
    assert _extract_image_url(_api_event(image=None)) == ""


# ── build_record ──────────────────────────────────────────────────────────────

_ACCESS_NOTE = (
    "Access Information Warehouse9 has level free entrance to the space and a "
    "gender neutral accessible toilet that can be accessed via a certified "
    "stairlift."
)


def test_build_record_full():
    record = build_record(_api_event())
    assert record is not None
    assert record["title"] == "Work presentation: Tender Routes"
    assert record["category"] == "worksharing"
    assert record["is_free"] is True
    # Held at Warehouse9, which is step-free.
    assert record["is_wheelchair_accessible"] is True
    assert record["venue_name"] == "Warehouse9"
    assert record["venue_address"] == "Rosenlunds Allé 5"
    assert record["external_source"] == "warehouse9"
    assert record["source_url"] == "https://warehouse9.dk/event/tender-routes/"
    assert record["image_url"].endswith(".png")
    # Datetimes round-trip as ISO strings.
    datetime.datetime.fromisoformat(record["start_datetime"])
    datetime.datetime.fromisoformat(record["end_datetime"])


def test_build_record_skips_without_title():
    assert build_record(_api_event(title="")) is None


def test_build_record_skips_without_url():
    assert build_record(_api_event(url="")) is None


def test_build_record_skips_without_start():
    assert build_record(_api_event(start="", end="")) is None


def test_build_record_without_end():
    record = build_record(_api_event(end=""))
    assert record is not None
    assert record["end_datetime"] is None


def test_build_record_unescapes_title():
    record = build_record(
        _api_event(title="*MADE TO BREAK\xa0by R. Hansen &#8211; Qlab residency")
    )
    assert record is not None
    assert record["title"] == "*MADE TO BREAK by R. Hansen – Qlab residency"


def test_build_record_cost_sets_price_note():
    record = build_record(_api_event(description="<p>A show.</p>", cost="80 DKK"))
    assert record is not None
    assert record["is_free"] is False
    assert record["price_note"] == "80 DKK"


def test_build_record_free_cost_is_free():
    record = build_record(_api_event(description="<p>A show.</p>", cost="Free"))
    assert record is not None
    assert record["is_free"] is True
    assert record["price_note"] == ""


# ── is_upcoming ───────────────────────────────────────────────────────────────


def test_is_upcoming_future():
    record = {"start_datetime": FUTURE.isoformat(), "end_datetime": None}
    assert is_upcoming(record) is True


def test_is_upcoming_past():
    record = {"start_datetime": PAST.isoformat(), "end_datetime": PAST.isoformat()}
    assert is_upcoming(record) is False


def test_is_upcoming_uses_end_when_running():
    # Started in the past but ends in the future → still upcoming.
    record = {"start_datetime": PAST.isoformat(), "end_datetime": FUTURE.isoformat()}
    assert is_upcoming(record) is True


_KUNSTHAL = {"venue": "Kunsthal X", "address": "Nyhavn 1", "city": "Copenhagen"}


def test_build_record_no_location_is_warehouse9_and_accessible():
    record = build_record(_api_event(venue=[]))
    assert record is not None
    assert record["venue_name"] == "Warehouse9"
    assert record["is_wheelchair_accessible"] is True


def test_build_record_other_venue_is_not_claimed():
    record = build_record(_api_event(venue=_KUNSTHAL))
    assert record is not None
    assert record["venue_name"] == "Kunsthal X"
    assert record["is_wheelchair_accessible"] is False


def test_build_record_access_note_in_description_is_used():
    record = build_record(
        _api_event(venue=_KUNSTHAL, description=f"<p>Party. {_ACCESS_NOTE}</p>")
    )
    assert record is not None
    assert record["is_wheelchair_accessible"] is True


def test_build_record_stated_denial_beats_the_venue():
    record = build_record(
        _api_event(description="<p>The loft is not wheelchair accessible.</p>")
    )
    assert record is not None
    assert record["is_wheelchair_accessible"] is False


# ── fetch_events ──────────────────────────────────────────────────────────────


def _response(
    payload: object = None,
    *,
    status: int = 200,
    content_type: str = "application/json; charset=UTF-8",
    text: str = "",
    headers: dict | None = None,
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.ok = status < 400
    resp.url = API_URL
    resp.text = text
    resp.headers = {"Content-Type": content_type, **(headers or {})}
    resp.json.return_value = payload
    return resp


def test_fetch_events_follows_pagination():
    next_url = f"{API_URL}/?per_page=50&page=2"
    session = MagicMock()
    session.get.side_effect = [
        _response({"events": [_api_event(title="A")], "next_rest_url": next_url}),
        _response({"events": [_api_event(title="B")]}),
    ]
    events = fetch_events(session, today=datetime.date(2026, 12, 6))
    assert [e["title"] for e in events] == ["A", "B"]
    first, second = session.get.call_args_list
    assert first.args == (API_URL,)
    since = datetime.date(2026, 12, 6) - datetime.timedelta(days=LOOKBACK_DAYS)
    assert first.kwargs["params"] == {"per_page": 50, "start_date": since.isoformat()}
    # The next page's URL carries the query itself.
    assert second.args == (next_url,)
    assert second.kwargs["params"] is None


def test_fetch_events_empty_listing():
    session = MagicMock()
    session.get.return_value = _response({"events": [], "total": 0})
    assert fetch_events(session) == []


def test_fetch_events_names_a_cloudflare_challenge():
    session = MagicMock()
    session.get.return_value = _response(
        status=403,
        content_type="text/html; charset=UTF-8",
        text="<!DOCTYPE html><title>Just a moment...</title>",
        headers={"cf-mitigated": "challenge"},
    )
    with pytest.raises(APIUnavailable, match=r"HTTP 403 .*Cloudflare challenge"):
        fetch_events(session)


def test_fetch_events_rejects_a_200_html_answer():
    session = MagicMock()
    session.get.return_value = _response(
        content_type="text/html", text="<html>maintenance</html>"
    )
    with pytest.raises(APIUnavailable, match="HTTP 200 .*maintenance"):
        fetch_events(session)


def test_fetch_events_rejects_invalid_json():
    resp = _response(text="{broken")
    resp.json.side_effect = ValueError("Expecting value")
    session = MagicMock()
    session.get.return_value = resp
    with pytest.raises(APIUnavailable, match="invalid JSON"):
        fetch_events(session)


def test_fetch_events_rejects_a_non_object_answer():
    session = MagicMock()
    session.get.return_value = _response([])
    with pytest.raises(APIUnavailable, match="answered list"):
        fetch_events(session)
