import calendar
import datetime
from pathlib import Path
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, Exists, OuterRef, Q
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.functional import cached_property
from django.views.generic import CreateView, DeleteView, TemplateView, UpdateView, View
from django.views.generic.detail import DetailView

from config.ratelimit import RateLimitMixin

from .forms import EventForm
from .images import validate_and_process
from .models import (
    OVERNIGHT_END,
    Event,
    EventCategory,
    current_events_q,
    hidden_events_q,
    past_events_q,
)
from .series import (
    Scope,
    attach_series_cards,
    create_series,
    first_per_series,
    plan_edit,
    scope_queryset,
    series_context,
    series_group,
)
from .sharing import apple_calendar_url, google_calendar_url, outlook_calendar_url
from .structured_data import event_jsonld, event_meta_description

EVENTS_PER_PAGE = 30
EVENT_FORM_TEMPLATE = "events/event_form.html"
MAX_UPCOMING_EVENTS_PER_USER = settings.MAX_UPCOMING_EVENTS_PER_USER
SEARCH_QUERY_MAX_LENGTH = 200
# Each search word adds five ILIKE scans over the listed events (title, venue,
# both descriptions, publisher); words past this many are ignored.
SEARCH_MAX_TERMS = 6
# GET limit for the public event list page. Every filter change, debounced
# search keystroke and page click is a request, and visitors behind a shared
# address (mobile carrier NAT, a studio's wifi) share one counter, so this has
# to sit well above what a single person clicking around produces; it is only
# meant to stop runaway scripted crawling.
PUBLIC_BROWSE_RATE_LIMIT = 120


# ---------------------------------------------------------------------------
# Helpers / mixins
# ---------------------------------------------------------------------------


def _get_quick_date_ranges():
    """Return ISO date strings for common quick-filter ranges."""
    today = datetime.date.today()
    week_start = today - datetime.timedelta(days=today.weekday())
    week_end = week_start + datetime.timedelta(days=6)
    next_week_start = week_start + datetime.timedelta(days=7)
    next_week_end = next_week_start + datetime.timedelta(days=6)
    month_start = today.replace(day=1)
    month_last_day = calendar.monthrange(today.year, today.month)[1]
    month_end = today.replace(day=month_last_day)
    next_month_start = month_end + datetime.timedelta(days=1)
    next_month_last_day = calendar.monthrange(
        next_month_start.year, next_month_start.month
    )[1]
    next_month_end = next_month_start.replace(day=next_month_last_day)
    saturday = week_start + datetime.timedelta(days=5)
    sunday = week_start + datetime.timedelta(days=6)
    weekend_start = max(today, saturday)
    return {
        "this_week": (today.isoformat(), week_end.isoformat()),
        "this_weekend": (weekend_start.isoformat(), sunday.isoformat()),
        "next_week": (next_week_start.isoformat(), next_week_end.isoformat()),
        "this_month": (month_start.isoformat(), month_end.isoformat()),
        "next_month": (next_month_start.isoformat(), next_month_end.isoformat()),
    }


def _advanced_filters_open(
    *,
    search_query,
    categories,
    publisher_slugs,
    is_free,
    is_wheelchair_accessible,
    date_from,
    date_to,
    quick_date_ranges,
):
    """True when a filter that only lives inside the "More filters" panel is
    active, so the disclosure should render open on page load."""
    if (
        search_query
        or categories
        or publisher_slugs
        or is_free
        or is_wheelchair_accessible
    ):
        return True
    if date_from or date_to:
        quickbar_ranges = {
            quick_date_ranges["this_week"],
            quick_date_ranges["next_week"],
        }
        if (date_from or "", date_to or "") not in quickbar_ranges:
            return True
    return False


def _attach_processed_image(form, event, image_file) -> bool:
    """Process the upload onto event.image; on invalid image, add a form error."""
    try:
        processed = validate_and_process(image_file)
    except ValidationError as exc:
        form.add_error("image", exc)
        return False
    event.image.save(processed.name, processed, save=False)
    return True


def _has_published_event():
    """Exists() test for a user with at least one published (non-draft) event,
    past or present; filter a User queryset with it."""
    return Exists(Event.objects.filter(submitted_by=OuterRef("pk"), is_draft=False))


def _has_community_publishers():
    """True if any community (non-system) publisher has a published event.

    Gates the catch-all "Other"/community badge on both pages: it only makes
    sense to subscribe to or filter by community events when some exist.
    """
    return Event.objects.filter(
        is_draft=False, submitted_by__is_system_account=False
    ).exists()


def _list_filter_publishers():
    """Publisher badges for the event list filters.

    The filter narrows the *visible* event set, so only system publishers that
    actually have events (past or present) get a badge — a publisher with no
    events (e.g. a retired scraper whose events were purged) would be a dead
    filter. Returns ``(system_publishers, has_community_publishers)``.
    """
    from django.contrib.auth import get_user_model

    User = get_user_model()
    system_publishers = User.objects.filter(
        _has_published_event(), is_system_account=True
    ).order_by("display_name")
    return system_publishers, _has_community_publishers()


def _subscribe_publishers():
    """Publisher badges for the subscribe page.

    Forward-looking: every active (non-disabled) system publisher is shown even
    when it has no current events, because it may publish future ones. Retired
    sources are deactivated (``is_active=False``) and therefore hidden. Returns
    ``(system_publishers, has_community_publishers)``.
    """
    from django.contrib.auth import get_user_model

    User = get_user_model()
    system_publishers = User.objects.filter(
        is_system_account=True, is_active=True
    ).order_by("display_name")
    return system_publishers, _has_community_publishers()


def _require_owner(request, obj) -> None:
    """Raise PermissionDenied unless *request.user* submitted *obj*."""
    if obj.submitted_by != request.user:
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied


class EventOwnerMixin:
    """Restrict access to the event owner. Returns 403 otherwise."""

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)  # type: ignore
        _require_owner(self.request, obj)  # type: ignore
        return obj


class UpcomingEventLimitMixin:
    """Blocks event creation/duplication once a user is at MAX_UPCOMING_EVENTS_PER_USER.

    System accounts (scrapers) are exempt.
    """

    def _upcoming_events_count(self, user) -> int:
        return Event.objects.filter(
            submitted_by=user,
            start_datetime__gte=timezone.now(),
        ).count()

    def _reject_if_over_event_limit(self, request):
        """Return a redirect response if *request.user* is at the limit, else None."""
        if (
            not request.user.is_system_account
            and self._upcoming_events_count(request.user)
            >= MAX_UPCOMING_EVENTS_PER_USER
        ):
            messages.error(
                request,
                f"You have reached the limit of {MAX_UPCOMING_EVENTS_PER_USER} "
                "upcoming events. Please delete or wait for some events to pass "
                "before submitting new ones.",
            )
            return redirect("my_events")
        return None


def _save_new_event(request, form, event) -> None:
    """Save a new event, with its other dates when it repeats."""
    plan = form.cleaned_data.get("series_plan")
    if plan is None:
        event.save()
        return
    create_series(event, plan)
    if plan.pattern is None:
        messages.info(request, f"{len(plan.spans)} dates were created.")
    else:
        messages.info(
            request, f"The event repeats: {len(plan.spans)} dates were created."
        )
    if plan.notice:
        messages.warning(request, plan.notice)


def _reprompt_image_if_needed(request, form) -> None:
    """Warn the user to re-attach their image after an unrelated validation error.

    Uploaded files aren't preserved across a failed submission, so if the
    image itself was valid but other fields weren't, the browser will have
    cleared the file input and the user needs to re-select it.
    """
    if "image" in request.FILES and "image" not in form.errors:
        messages.warning(
            request,
            "Please re-select your image — it wasn't kept after the "
            "form errors below were fixed.",
        )


class EventCreateView(
    RateLimitMixin, LoginRequiredMixin, UpcomingEventLimitMixin, CreateView
):
    rate_limit_key = "event_create"
    rate_limit_limit = 20
    rate_limit_window = 3600
    rate_limit_by_user = True

    model = Event
    form_class = EventForm
    template_name = EVENT_FORM_TEMPLATE

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            over_limit_response = self._reject_if_over_event_limit(request)
            if over_limit_response:
                return over_limit_response
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["creation"] = True
        kwargs["user"] = self.request.user
        return kwargs

    def form_invalid(self, form):
        _reprompt_image_if_needed(self.request, form)
        return super().form_invalid(form)

    def form_valid(self, form):
        event = form.save(commit=False)
        event.submitted_by = self.request.user
        event.is_draft = self.request.POST.get("submit_action") == "draft"

        image_file = form.cleaned_data.get("image")

        if image_file and not _attach_processed_image(form, event, image_file):
            return self.form_invalid(form)

        _save_new_event(self.request, form, event)

        if event.is_draft:
            messages.success(self.request, "Your event has been saved as a draft.")
        else:
            messages.success(self.request, "Your event has been submitted.")
        return redirect("event_detail", slug=event.slug)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["page_title"] = "Submit an Event"
        return ctx


def _parse_date_safe(value):
    """Parse a date string, returning None on failure."""
    try:
        return parse_date(value)
    except ValueError, TypeError:
        return None


# Date filters are clamped to this range: it covers every event, and keeps
# extreme user input (0001-01-01, 9999-12-31) from overflowing datetime
# arithmetic or the UTC conversion.
_MIN_FILTER_DATE = datetime.date(1900, 1, 1)
_MAX_FILTER_DATE = datetime.date(9000, 1, 1)


def _local_midnight(day: datetime.date) -> datetime.datetime:
    """Start of *day* in the current timezone, as an aware datetime."""
    day = min(max(day, _MIN_FILTER_DATE), _MAX_FILTER_DATE)
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time.min))


def _filtered_event_queryset(request):
    """Return `(queryset, filter_state)` for the shared event filter UI.

    Applies the same filters as the event list view (category, publisher,
    date range, is_free, is_wheelchair_accessible, search) to a base
    queryset that excludes drafts and past events too old to list (see
    hidden_events_q: scraped events past retention, user events past
    USER_EVENT_HIDE_AFTER_DAYS). Callers are responsible for any
    upcoming/past toggle and ordering.
    """
    from django.contrib.auth import get_user_model

    User = get_user_model()
    qs = (
        Event.objects.filter(is_draft=False)
        .exclude(hidden_events_q())
        .select_related("submitted_by")
    )

    # --- Filter: category (multi-value) ---
    categories = request.GET.getlist("category")
    valid_categories = {c.value for c in EventCategory}
    categories = [c for c in categories if c in valid_categories]
    if categories:
        qs = qs.filter(category__in=categories)

    # --- Filter: publisher (multi-value) ---
    publisher_slugs = request.GET.getlist("publisher")
    if publisher_slugs:
        system_user_ids = User.objects.filter(
            is_system_account=True,
            display_name_slug__in=[s for s in publisher_slugs if s != "other"],
        ).values_list("id", flat=True)

        q = Q()
        if any(s != "other" for s in publisher_slugs):
            q |= Q(submitted_by__in=system_user_ids)
        if "other" in publisher_slugs:
            all_system_ids = User.objects.filter(is_system_account=True).values_list(
                "id", flat=True
            )
            q |= ~Q(submitted_by__in=all_system_ids)
        qs = qs.filter(q)

    # --- Filter: date range ---
    date_from = request.GET.get("date_from")
    date_to = request.GET.get("date_to")
    today_str = datetime.date.today().isoformat()
    # The date range is "active" (non-default) only if date_to is set or
    # date_from is something other than today's date.
    date_range_active = bool(date_to or (date_from and date_from != today_str))

    # Compared as local-midnight datetimes rather than with __date, which
    # wraps the column in a timezone conversion + cast and so can't use the
    # start_datetime index.
    if date_from:
        d = _parse_date_safe(date_from)
        if d:
            # Overlap, not just starts: an event that began earlier is still
            # listed on the days it runs. One ending by OVERNIGHT_END on the
            # first day was the night before's.
            morning = _local_midnight(d) + datetime.timedelta(hours=OVERNIGHT_END.hour)
            qs = qs.filter(
                Q(start_datetime__gte=_local_midnight(d)) | Q(end_datetime__gt=morning)
            )
    if date_to:
        d = _parse_date_safe(date_to)
        if d:
            qs = qs.filter(
                start_datetime__lt=_local_midnight(
                    min(d, _MAX_FILTER_DATE) + datetime.timedelta(days=1)
                )
            )

    # --- Filter: free / wheelchair accessible ---
    if request.GET.get("is_free") == "1":
        qs = qs.filter(is_free=True)
    if request.GET.get("is_wheelchair_accessible") == "1":
        qs = qs.filter(is_wheelchair_accessible=True)

    # --- Filter: search ---
    search_query = request.GET.get("q", "").strip()[:SEARCH_QUERY_MAX_LENGTH]
    for term in search_query.split()[:SEARCH_MAX_TERMS]:
        qs = qs.filter(
            Q(title__icontains=term)
            | Q(venue_name__icontains=term)
            | Q(description__icontains=term)
            | Q(description_en__icontains=term)
            | Q(submitted_by__display_name__icontains=term)
        )

    filter_state = {
        "categories": categories,
        "publisher_slugs": publisher_slugs,
        "date_from": date_from,
        "date_to": date_to,
        "search_query": search_query,
        "date_range_active": date_range_active,
    }
    return qs, filter_state


def _filter_panel_context(request, filter_state):
    """Filter-panel context for the event list view.

    Builds the quick date ranges, publisher badges, and selected-filter
    state consumed by ``events/partials/event_filter_panel.html`` on both
    pages, from the ``filter_state`` returned by ``_filtered_event_queryset``.

    HTMX requests only re-render the results partial, which has no publisher
    badges, so their queries are skipped there.
    """
    categories = filter_state["categories"]
    publisher_slugs = filter_state["publisher_slugs"]
    date_from = filter_state["date_from"]
    date_to = filter_state["date_to"]
    search_query = filter_state["search_query"]

    today = datetime.date.today()
    week_start = today - datetime.timedelta(days=today.weekday())
    week_end = week_start + datetime.timedelta(days=6)
    quick_date_ranges = _get_quick_date_ranges()
    is_free = request.GET.get("is_free") == "1"
    is_wheelchair_accessible = request.GET.get("is_wheelchair_accessible") == "1"

    ctx = {
        "category_choices": EventCategory.choices,
        "selected_categories": categories,
        "selected_publishers": publisher_slugs,
        "date_from": date_from or "",
        "date_to": date_to or "",
        "today": today.isoformat(),
        "week_start": week_start,
        "week_end": week_end,
        "date_range_active": filter_state["date_range_active"],
        "is_free": is_free,
        "is_wheelchair_accessible": is_wheelchair_accessible,
        "search_query": search_query,
        "quick_date_ranges": quick_date_ranges,
        "advanced_filters_open": _advanced_filters_open(
            search_query=search_query,
            categories=categories,
            publisher_slugs=publisher_slugs,
            is_free=is_free,
            is_wheelchair_accessible=is_wheelchair_accessible,
            date_from=date_from,
            date_to=date_to,
            quick_date_ranges=quick_date_ranges,
        ),
    }
    if not request.headers.get("HX-Request"):
        system_publishers, has_community_publishers = _list_filter_publishers()
        ctx["system_publishers"] = system_publishers
        ctx["has_community_publishers"] = has_community_publishers
    return ctx


class _KnownCountPaginator(Paginator):
    """Paginator whose total is already known, saving its COUNT(*) query."""

    def __init__(self, object_list, per_page, *, count):
        super().__init__(object_list, per_page)
        self._known_count = count

    @cached_property
    def count(self):
        return self._known_count


# Columns the list templates never read; deferring them keeps the
# (up to 4000-char) descriptions and their translations off the wire.
UNUSED_LISTING_FIELDS = ("description", "description_da", "description_en")


def _set_listing_days(events, *, group_ongoing, now) -> None:
    """Set each event's `listing_day`: the day heading it is listed under, or
    None ("Ongoing") for one that began before today and is still running."""
    today = timezone.localdate()
    for event in events:
        day = event.local_start_date
        ongoing = group_ongoing and day < today and not event.is_over(now)
        event.listing_day = None if ongoing else day


class EventListView(RateLimitMixin, View):
    rate_limit_key = "event_list"
    rate_limit_limit = PUBLIC_BROWSE_RATE_LIMIT
    rate_limit_window = 60  # per minute per IP
    rate_limit_methods = ["GET"]

    template_name = "events/event_list.html"
    partial_template_name = "events/partials/event_list_results.html"

    def get(self, request):
        from django.shortcuts import render

        qs, filter_state = _filtered_event_queryset(request)
        date_range_active = filter_state["date_range_active"]

        # --- Counts for upcoming/past toggle (computed after other filters) ---
        # A series is one listing entry, so these count series (and single
        # events), plus the dates behind them. One aggregate for all; the
        # paginator reuses it instead of running its own COUNT(*), so the
        # (possibly search-filtered) set is scanned once rather than again.
        now = timezone.now()
        upcoming = current_events_q(now)
        past = past_events_q(now)
        counts = qs.annotate(series_group=series_group()).aggregate(
            upcoming=Count("series_group", filter=upcoming, distinct=True),
            past=Count("series_group", filter=past, distinct=True),
            both=Count("series_group", distinct=True),
            upcoming_dates=Count("pk", filter=upcoming),
            past_dates=Count("pk", filter=past),
        )
        upcoming_count = counts["upcoming"]
        past_count = counts["past"]

        # --- Filter: upcoming vs past ---
        # When a date range is explicitly set, bypass the toggle — the user has
        # already specified the time window and applying past/upcoming on top would
        # silently discard half the results with no visible explanation.
        show_past = request.GET.get("past") == "1"
        if date_range_active:
            dated = qs
            total = counts["both"]
            date_count = counts["upcoming_dates"] + counts["past_dates"]
        elif show_past:
            dated = qs.filter(past)
            total = past_count
            date_count = counts["past_dates"]
        else:
            dated = qs.filter(upcoming)
            total = upcoming_count
            date_count = counts["upcoming_dates"]
        descending = show_past and not date_range_active
        # One card per series, at its first date in range (latest for past).
        qs = first_per_series(dated, descending=descending)
        if descending:
            qs = qs.order_by("-start_datetime", "-id")
        else:
            qs = qs.order_by("start_datetime", "id")

        # --- Pagination ---
        qs = qs.defer(*UNUSED_LISTING_FIELDS)
        paginator = _KnownCountPaginator(qs, EVENTS_PER_PAGE, count=total)
        page_number = request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)
        date_from = filter_state["date_from"]
        attach_series_cards(
            page_obj.object_list,
            dated,
            range_active=date_range_active,
            single_day=bool(date_from and date_from == filter_state["date_to"]),
        )
        range_start = _parse_date_safe(date_from) if date_from else None
        _set_listing_days(
            page_obj.object_list,
            # Only where they all sort first: not among past events.
            group_ongoing=(
                range_start is not None and range_start >= timezone.localdate()
                if date_range_active
                else not show_past
            ),
            now=now,
        )

        # Build a query string with all current params except `page`, so
        # pagination links preserve active filters.
        params = request.GET.copy()
        params.pop("page", None)
        base_query_string = params.urlencode()

        ctx = {
            "page_obj": page_obj,
            "base_query_string": base_query_string,
            "events": page_obj.object_list,
            "show_past": show_past,
            "upcoming_count": upcoming_count,
            "past_count": past_count,
            "date_count": date_count,
        }
        ctx.update(_filter_panel_context(request, filter_state))

        # HTMX: return only the results partial
        if request.headers.get("HX-Request"):
            return render(request, self.partial_template_name, ctx)

        return render(request, self.template_name, ctx)


class EventDetailView(DetailView):
    model = Event
    template_name = "events/event_detail.html"
    slug_field = "slug"
    slug_url_kwarg = "slug"

    def get_object(self, queryset=None):
        event = get_object_or_404(
            Event.objects.select_related("submitted_by"), slug=self.kwargs["slug"]
        )
        if event.is_draft:
            user = self.request.user
            if not user.is_authenticated or user != event.submitted_by:
                from django.http import Http404

                raise Http404
        return event

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        event = self.object
        ical_absolute = self.request.build_absolute_uri(
            reverse("event_ical_single", kwargs={"slug": event.slug})
        )
        context["google_calendar_url"] = google_calendar_url(event)
        context["outlook_calendar_url"] = outlook_calendar_url(event)
        context["apple_calendar_url"] = apple_calendar_url(ical_absolute)
        context["og_image_url"] = self.request.build_absolute_uri(
            event.display_image_url
        )
        context["meta_description"] = event_meta_description(event)
        if not event.is_draft:
            context["event_jsonld"] = event_jsonld(event, self.request)
        context["series"] = series_context(event, self.request.user)
        return context


class MyEventsView(LoginRequiredMixin, View):
    def get(self, request):
        return redirect("publisher_profile", slug=request.user.display_name_slug)


class EventUpdateView(RateLimitMixin, LoginRequiredMixin, EventOwnerMixin, UpdateView):
    rate_limit_key = "event_update"
    rate_limit_limit = 20
    rate_limit_window = 60  # 20 requests per minute per user
    rate_limit_by_user = True
    model = Event
    form_class = EventForm
    template_name = EVENT_FORM_TEMPLATE
    slug_field = "slug"
    slug_url_kwarg = "slug"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["creation"] = False
        kwargs["user"] = self.request.user
        kwargs["scope"] = self.request.GET.get("scope")
        return kwargs

    def form_invalid(self, form):
        _reprompt_image_if_needed(self.request, form)
        return super().form_invalid(form)

    def form_valid(self, form):
        event = form.save(commit=False)

        submit_action = self.request.POST.get("submit_action")
        if submit_action == "draft":
            event.is_draft = True
        elif submit_action == "publish":
            event.is_draft = False
        # If neither button was used (fallback), keep existing value.

        # Planned before the image is processed, so a rejected series edit
        # doesn't leave an uploaded file behind.
        try:
            series_edit = _plan_series_edit(form, event, self.request.user)
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)

        image_file = form.cleaned_data.get("image")

        if image_file and not _attach_processed_image(form, event, image_file):
            return self.form_invalid(form)

        if series_edit is None:
            event.save()
            target = event
        else:
            try:
                target = series_edit.apply()
            except ValidationError as exc:
                form.add_error(None, exc)
                return self.form_invalid(form)
            if series_edit.notice:
                messages.warning(self.request, series_edit.notice)
        if submit_action in ("draft", "publish") and target is not None:
            _sync_series_publish_state(target)
        return self._saved(target)

    def _saved(self, event):
        """Redirect after saving; *event* is None when the edit removed it
        and nothing remains in its scope."""
        if event is None:
            messages.success(self.request, "Events updated.")
            return redirect("my_events")
        if event.is_draft:
            messages.success(self.request, "Event saved as draft.")
        else:
            messages.success(self.request, "Event updated.")
        return redirect("event_detail", slug=event.slug)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["page_title"] = "Edit Event"
        return ctx


def _sync_series_publish_state(event):
    """Give every date of *event*'s series its publish state.

    Publishing is all-or-nothing for a series, whatever dates an edit's
    scope covers, so a series is never listed with some dates missing.
    """
    if event.series_id is None:
        return
    scope_queryset(event, Scope.ALL).exclude(is_draft=event.is_draft).update(
        is_draft=event.is_draft, updated_at=timezone.now()
    )


def _plan_series_edit(form, event, user):
    """Plan an edit that goes beyond this one event, or return None.

    That's an edit of an occurrence with scope "this and following" / "all",
    or a single event given a repeat rule or specific dates.
    """
    scope = form.cleaned_data.get("scope") or Scope.THIS
    pattern = form.cleaned_data.get("pattern")
    dates = form.cleaned_data.get("dates")
    if form.series is not None and scope == Scope.THIS:
        return None
    if form.series is None and pattern is None and dates is None:
        return None
    original = Event.objects.select_related("series").get(pk=event.pk)
    return plan_edit(
        event,
        original,
        scope=Scope(scope),
        pattern=pattern,
        ends=form.cleaned_data.get("ends"),
        ends_changed=form.ends_changed,
        changed_fields=form.changed_data,
        user=user,
        dates=dates,
    )


class EventDeleteView(LoginRequiredMixin, EventOwnerMixin, DeleteView):
    model = Event
    template_name = "events/event_confirm_delete.html"
    success_url = reverse_lazy("my_events")
    slug_field = "slug"
    slug_url_kwarg = "slug"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        event = self.object
        if event.series_id:
            context["scope_counts"] = {
                scope: scope_queryset(event, scope).count() for scope in Scope
            }
        return context

    def form_valid(self, form):
        from django.db import transaction

        events = scope_queryset(self.object, self.request.POST.get("scope", ""))
        with transaction.atomic():
            count, _ = events.delete()
        if count > 1:
            messages.success(self.request, f"{count} events deleted.")
        else:
            messages.success(self.request, "Event deleted.")
        return redirect(self.get_success_url())


class EventDuplicateView(
    RateLimitMixin, LoginRequiredMixin, UpcomingEventLimitMixin, View
):
    rate_limit_key = "event_duplicate"
    rate_limit_limit = 20
    rate_limit_window = 60  # 20 requests per minute per user
    rate_limit_by_user = True

    def _render_form(self, request, form, source):
        from django.shortcuts import render

        return render(
            request,
            EVENT_FORM_TEMPLATE,
            {
                "form": form,
                "page_title": "Duplicate Event",
                "source_image": source.image or None,
            },
        )

    def get(self, request, slug):
        source = get_object_or_404(Event, slug=slug)
        _require_owner(request, source)
        over_limit_response = self._reject_if_over_event_limit(request)
        if over_limit_response:
            return over_limit_response
        form = EventForm(
            creation=True,
            initial={
                "title": source.title,
                "description": source.description,
                "venue_name": source.venue_name,
                "venue_address": source.venue_address,
                "category": source.category,
                "is_free": source.is_free,
                "is_wheelchair_accessible": source.is_wheelchair_accessible,
                "price_note": source.price_note,
                "source_url": source.source_url,
            },
        )
        return self._render_form(request, form, source)

    def post(self, request, slug):
        from django.core.files.base import ContentFile

        source = get_object_or_404(Event, slug=slug)
        _require_owner(request, source)
        over_limit_response = self._reject_if_over_event_limit(request)
        if over_limit_response:
            return over_limit_response
        form = EventForm(request.POST, request.FILES, creation=True, user=request.user)
        if not form.is_valid():
            return self._render_form(request, form, source)

        event = form.save(commit=False)
        event.submitted_by = request.user
        event.is_draft = request.POST.get("submit_action") == "draft"
        image_file = form.cleaned_data.get("image")
        if image_file:
            if not _attach_processed_image(form, event, image_file):
                return self._render_form(request, form, source)
        elif source.image and request.POST.get("copy_source_image"):
            source.image.open()
            event.image.save(
                source.image.name.split("/")[-1],
                ContentFile(source.image.read()),
                save=False,
            )
            source.image.close()
        _save_new_event(request, form, event)
        if event.is_draft:
            messages.success(request, "Event duplicated and saved as draft.")
        else:
            messages.success(request, "Event duplicated.")
        return redirect("event_detail", slug=event.slug)


class EventRecurrencePreviewView(RateLimitMixin, LoginRequiredMixin, View):
    """HTMX partial for the event form: the dates a repeat rule produces.

    Posted the form's date and repeat fields (plus `event`, the slug, when
    editing) on every change, so the owner sees the dates, and any cut-off
    notice, before saving. Uses the same planning code as the save.
    """

    rate_limit_key = "event_recurrence_preview"
    rate_limit_limit = 120
    rate_limit_window = 60
    rate_limit_by_user = True

    def post(self, request):
        from django.shortcuts import render

        from .forms import RECURRENCE_FIELDS

        instance = None
        if slug := request.POST.get("event"):
            instance = get_object_or_404(
                Event.objects.select_related("series"), slug=slug
            )
            _require_owner(request, instance)
        form = EventForm(
            request.POST,
            instance=instance,
            creation=instance is None,
            user=request.user,
        )
        form.is_valid()
        errors = [e for name in RECURRENCE_FIELDS for e in form.errors.get(name, [])]
        # Date/time errors are shown at their own fields; don't repeat them.
        date_fields = ("date", "start_time", "end_time", "end_date")
        blocked = any(name in form.errors for name in date_fields)
        context = {
            "errors": errors,
            "blocked": blocked
            and form.repeat_applies
            and bool(form.data.get("repeat")),
            "editing": instance is not None,
        }
        if not errors and not blocked and form.repeat_applies:
            try:
                context.update(self._dates(form, instance, request.user))
            except ValidationError as exc:
                context["errors"] = exc.messages
        return render(request, "events/partials/recurrence_preview.html", context)

    @staticmethod
    def _dates(form, instance, user) -> dict:
        if instance is None:
            plan = form.cleaned_data.get("series_plan")
            if plan is None:
                return {}
            return {"dates": [start for start, _ in plan.spans], "notice": plan.notice}
        if "start_datetime" not in form.cleaned_data:
            return {}
        edit = _plan_series_edit(form, form.instance, user)
        if edit is None:
            return {}
        return {
            "dates": edit.upcoming_dates,
            "notice": edit.notice,
            "added": len(edit.creates),
            "removed": len(edit.deletes) + (edit.event_span is None),
        }


class EventToggleDraftView(RateLimitMixin, LoginRequiredMixin, View):
    rate_limit_key = "event_update"
    rate_limit_limit = 20
    rate_limit_window = 60
    rate_limit_by_user = True

    def post(self, request, slug):
        event = get_object_or_404(Event, slug=slug)
        _require_owner(request, event)
        event.is_draft = not event.is_draft
        # Publishing is all-or-nothing for a series, so it never shows up
        # with gaps. A bulk update: saving changes nothing else.
        count = scope_queryset(event, Scope.ALL).update(
            is_draft=event.is_draft, updated_at=timezone.now()
        )
        noun = f"{count} events" if count > 1 else "Event"
        if event.is_draft:
            messages.success(request, f"{noun} saved as draft.")
        else:
            messages.success(request, f"{noun} published.")
        return redirect("event_detail", slug=event.slug)


def _webcal_url(url: str) -> str:
    """``webcal://`` form of an http(s) feed URL.

    Calendar apps (Apple Calendar, Outlook, Thunderbird) treat a webcal link
    as "subscribe to this calendar", whereas following the plain https URL
    downloads a one-off ``.ics`` that gets imported once and never updates.
    """
    return "webcal://" + url.split("://", 1)[1]


def _google_subscribe_url(url: str) -> str:
    """Google Calendar "add by URL" link for a feed URL."""
    return "https://calendar.google.com/calendar/r?" + urlencode(
        {"cid": _webcal_url(url)}
    )


class SubscribeView(TemplateView):
    template_name = "events/subscribe.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["category_choices"] = EventCategory.choices
        publishers, has_community_publishers = _subscribe_publishers()
        ctx["publishers"] = publishers
        ctx["has_community_publishers"] = has_community_publishers
        ical_url = self.request.build_absolute_uri(reverse("event_ical_feed"))
        ctx["ical_url"] = ical_url
        ctx["ical_webcal_url"] = _webcal_url(ical_url)
        ctx["ical_google_url"] = _google_subscribe_url(ical_url)
        ctx["rss_url"] = self.request.build_absolute_uri(reverse("event_rss_feed"))
        return ctx


GUIDE_MARKDOWN_PATH = Path(__file__).resolve().parent / "content" / "guide.md"


class GuideView(TemplateView):
    """Render the static Guide page from a Markdown source file."""

    template_name = "guide.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["guide_markdown"] = GUIDE_MARKDOWN_PATH.read_text(encoding="utf-8")
        return ctx
