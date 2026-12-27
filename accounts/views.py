import hashlib
import logging
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, logout, update_session_auth_hash
from django.contrib.auth import views as auth_views
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View

from config.ratelimit import RateLimitMixin, check_rate_limit, get_client_ip
from events.models import Event, current_events_q, past_events_q
from events.structured_data import publisher_jsonld

from .forms import (
    AccountDeleteForm,
    ClaimCodeForm,
    ClaimRegisterForm,
    CustomAuthenticationForm,
    ProfileForm,
    ResendVerificationForm,
)
from .models import ClaimCode, generate_claim_code

User = get_user_model()
logger = logging.getLogger(__name__)


class ReauthRateLimitMixin(RateLimitMixin):
    """Per-user limit on the forms that re-check the current password.

    Change password, delete account and the profile form (current password
    required to change the email) share one counter, so a hijacked session
    can't brute-force the password through them. Listed after
    LoginRequiredMixin, so anonymous requests are redirected uncounted.
    """

    rate_limit_key = "reauth"
    rate_limit_limit = 20
    rate_limit_window = 3600
    rate_limit_by_user = True


class AccountDeleteView(LoginRequiredMixin, ReauthRateLimitMixin, View):
    template_name = "accounts/account_delete_confirm.html"

    def get(self, request):
        form = AccountDeleteForm(request.user)
        return render(request, self.template_name, {"form": form})

    def post(self, request):
        user = request.user
        form = AccountDeleteForm(user, request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {"form": form})
        if form.cleaned_data["delete_posts"]:
            user.events.all().delete()
        else:
            # Only their owner can open drafts, so without one they'd be stuck.
            user.events.filter(is_draft=True).delete()
            user.events.update(submitted_by=None)
        logout(request)
        user.delete()
        messages.success(request, "Your account has been deleted.")
        return redirect("/")


class EmailVerifiedView(View):
    def get(self, request):
        return render(request, "accounts/email_verified.html")


class AccountProfileView(LoginRequiredMixin, View):
    """Redirects to the user's public profile page."""

    def get(self, request):
        return redirect("publisher_profile", slug=request.user.display_name_slug)


class EditProfileView(LoginRequiredMixin, ReauthRateLimitMixin, View):
    def get(self, request):
        form = ProfileForm(instance=request.user)
        return render(request, "accounts/account_profile.html", {"form": form})

    def post(self, request):
        form = ProfileForm(request.POST, instance=request.user)
        if form.is_valid():
            email_changed = form.email_changed
            new_email = form.cleaned_data.get("email", "")
            form.save()
            if email_changed:
                self._send_email_change_confirmation(request, new_email)
                messages.success(
                    request,
                    "Profile updated. Check your inbox to confirm your new "
                    "email address — your login email won't change until "
                    "you do.",
                )
            else:
                messages.success(request, "Profile updated.")
            return redirect("publisher_profile", slug=request.user.display_name_slug)
        return render(request, "accounts/account_profile.html", {"form": form})

    @staticmethod
    def _send_email_change_confirmation(request, new_email: str) -> None:
        """Add *new_email* as an unverified address and email a confirm link.

        User.email is left untouched here; allauth's email_confirmed flow
        (ACCOUNT_CHANGE_EMAIL=True) promotes the new address to primary and
        removes the old one only once the user clicks the confirmation link.

        Drops any other unverified, non-primary EmailAddress this user
        already holds first — otherwise repeated "change my email" requests
        (typo, resend, changed their mind) pile up stale pending rows that
        never get cleaned up on their own.
        """
        from allauth.account.models import EmailAddress

        EmailAddress.objects.filter(
            user=request.user, verified=False, primary=False
        ).delete()
        EmailAddress.objects.add_email(request, request.user, new_email, confirm=True)


def _styled_password_change_form(user, data=None):
    form = PasswordChangeForm(user=user, data=data)
    for field in form.fields.values():
        field.widget.attrs.setdefault("class", "form-input")
    return form


class ChangePasswordView(LoginRequiredMixin, ReauthRateLimitMixin, View):
    def get(self, request):
        form = _styled_password_change_form(request.user)
        return render(request, "accounts/change_password.html", {"form": form})

    def post(self, request):
        form = _styled_password_change_form(request.user, data=request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            messages.success(request, "Password changed successfully.")
            return redirect("publisher_profile", slug=request.user.display_name_slug)
        return render(request, "accounts/change_password.html", {"form": form})


class RateLimitedLoginView(RateLimitMixin, auth_views.LoginView):
    rate_limit_key = "login"
    rate_limit_limit = 20
    rate_limit_window = 3600

    template_name = "accounts/login.html"
    authentication_form = CustomAuthenticationForm

    def form_valid(self, form):
        from allauth.account.models import EmailAddress

        user = form.get_user()
        # Block login only if the address the user is logging in with is
        # itself unverified. Scoping to user.email (rather than "any
        # unverified row on this user") matters once EditProfileView can
        # leave a *different*, not-yet-confirmed address on the account
        # (see _send_email_change_confirmation) — that pending row must
        # never lock the user out of their still-verified login email.
        # Users without an EmailAddress record (e.g. created via management
        # commands or before allauth was added) are allowed through.
        if EmailAddress.objects.filter(
            user=user, email__iexact=user.email, verified=False
        ).exists():
            messages.error(
                self.request,
                "Please verify your email address before logging in. "
                "Check your inbox for the verification link, or request a new "
                "one below.",
            )
            return self.form_invalid(form)
        return super().form_valid(form)


class ResendVerificationView(RateLimitMixin, View):
    """Email a new verification link to an address that isn't verified yet.

    The way out for someone whose first email got lost or whose link expired:
    their claim code is spent and they can't log in. The answer is the same
    whatever the address, so it doesn't reveal who has an account.
    """

    rate_limit_key = "resend_verification"
    rate_limit_limit = 5
    rate_limit_window = 3600

    # Per address too, so nobody's inbox can be flooded from several IPs.
    emails_per_address = 3

    template_name = "accounts/resend_verification.html"

    def get(self, request):
        return render(request, self.template_name, {"form": ResendVerificationForm()})

    def post(self, request):
        form = ResendVerificationForm(request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {"form": form})
        self._resend(request, form.cleaned_data["email"])
        messages.info(
            request,
            "If that address has an account waiting to be verified, we've sent "
            "it a new link. If you can't find it, also check the spam folder.",
        )
        return redirect("login")

    def _resend(self, request, email: str) -> None:
        from allauth.account.models import EmailAddress

        address = EmailAddress.objects.filter(
            email__iexact=email, verified=False, user__is_active=True
        ).first()
        if address is None:
            return
        digest = hashlib.sha256(address.email.lower().encode()).hexdigest()
        if check_rate_limit(
            f"rl:resend_verification:address:{digest}",
            self.emails_per_address,
            self.rate_limit_window,
        ):
            return
        try:
            address.send_confirmation(request)
        except Exception:
            logger.exception("Could not send a verification email")


class RateLimitedPasswordResetView(RateLimitMixin, auth_views.PasswordResetView):
    rate_limit_key = "password_reset"
    rate_limit_limit = 5
    rate_limit_window = 3600

    template_name = "accounts/password_reset.html"
    success_url = "/accounts/password-reset/done/"


class PublisherListView(View):
    def get(self, request):
        upcoming = (
            Event.objects.filter(
                current_events_q(), submitted_by=OuterRef("pk"), is_draft=False
            )
            .order_by()
            .values("submitted_by")
            .annotate(n=Count("pk"))
            .values("n")
        )
        publishers = User.objects.publishers().annotate(
            upcoming_count=Coalesce(Subquery(upcoming), 0)
        )
        return render(
            request, "accounts/publisher_list.html", {"publishers": publishers}
        )


PUBLISHER_EVENTS_PER_PAGE = 30


class PublisherProfileView(View):
    def get(self, request, slug):
        from events.series import attach_series_cards, first_per_series
        from events.views import UNUSED_LISTING_FIELDS

        publisher = get_object_or_404(User, display_name_slug=slug)
        is_own_profile = request.user.is_authenticated and request.user == publisher

        # Base queryset: published events only (drafts shown separately for own profile)
        qs = Event.objects.filter(
            submitted_by=publisher, is_draft=False
        ).select_related("submitted_by")

        show_past = request.GET.get("past") == "1"
        now = timezone.now()
        # A series is listed once: at its next date (its latest for past).
        if show_past:
            dated = qs.filter(past_events_q(now))
            qs = first_per_series(dated, descending=True).order_by(
                "-start_datetime", "-id"
            )
        else:
            dated = qs.filter(current_events_q(now))
            qs = first_per_series(dated).order_by("start_datetime", "id")
        # Paginated, without the (long) description columns the cards never
        # read: a scraper account can have hundreds of upcoming events.
        page_obj = Paginator(
            qs.defer(*UNUSED_LISTING_FIELDS), PUBLISHER_EVENTS_PER_PAGE
        ).get_page(request.GET.get("page", 1))
        events = list(page_obj.object_list)
        attach_series_cards(events, dated)

        drafts = None
        if is_own_profile:
            dated_drafts = Event.objects.filter(
                submitted_by=publisher, is_draft=True
            ).select_related("submitted_by")
            drafts = list(
                first_per_series(dated_drafts)
                .order_by("start_datetime", "id")
                .defer(*UNUSED_LISTING_FIELDS)
            )
            attach_series_cards(drafts, dated_drafts)

        return render(
            request,
            "accounts/publisher_profile.html",
            {
                "publisher": publisher,
                "publisher_jsonld": publisher_jsonld(publisher),
                "events": events,
                "page_obj": page_obj,
                "show_past": show_past,
                "is_own_profile": is_own_profile,
                "drafts": drafts,
            },
        )


class ClaimCodeView(RateLimitMixin, View):
    rate_limit_key = "claim"
    rate_limit_limit = 5
    rate_limit_window = 3600

    def get(self, request):
        form = ClaimCodeForm()
        return render(request, "accounts/claim.html", {"form": form})

    def post(self, request):
        form = ClaimCodeForm(request.POST)
        if not form.is_valid():
            return render(request, "accounts/claim.html", {"form": form})

        code_value = form.cleaned_data["code"]
        invalid_msg = "Invalid or expired code."

        # Unify the code path so "code not found" and "code found but invalid"
        # produce the same response and similar timing, reducing timing side-channels.
        try:
            claim_code = ClaimCode.objects.get(code__iexact=code_value)
        except ClaimCode.DoesNotExist:
            logger.warning(
                "Invalid claim code attempt: %s from %s",
                code_value,
                get_client_ip(request),
            )
            form.add_error("code", invalid_msg)
            return render(request, "accounts/claim.html", {"form": form})

        if claim_code.is_claimed or claim_code.is_expired:
            form.add_error("code", invalid_msg)
            return render(request, "accounts/claim.html", {"form": form})

        request.session["claim_code"] = claim_code.code
        return redirect("claim_register")


class ClaimRegisterView(View):
    def dispatch(self, request, *args, **kwargs):
        code_value = request.session.get("claim_code")
        if not code_value:
            return redirect("claim")
        try:
            self.claim_code = ClaimCode.objects.get(code=code_value)
        except ClaimCode.DoesNotExist:
            request.session.pop("claim_code", None)
            messages.error(request, "Invalid claim code. Please try again.")
            return redirect("claim")
        if not self.claim_code.is_valid:
            request.session.pop("claim_code", None)
            messages.error(request, "This code is no longer valid. Please try again.")
            return redirect("claim")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        form = ClaimRegisterForm()
        return render(request, "accounts/register.html", {"form": form})

    def post(self, request):
        form = ClaimRegisterForm(request.POST)
        if not form.is_valid():
            return render(request, "accounts/register.html", {"form": form})

        from allauth.account.models import EmailAddress

        # Re-check code validity inside a transaction to prevent races
        try:
            with transaction.atomic():
                claim_code = ClaimCode.objects.select_for_update().get(
                    pk=self.claim_code.pk
                )
                if not claim_code.is_valid:
                    request.session.pop("claim_code", None)
                    messages.error(
                        request, "This code is no longer valid. Please try again."
                    )
                    return redirect("claim")

                user = User.objects.create_user(
                    email=form.cleaned_data["email"],
                    password=form.cleaned_data["password1"],
                    display_name=form.cleaned_data["display_name"],
                )

                claim_code.claimed_by = user
                claim_code.claimed_at = timezone.now()
                claim_code.save(update_fields=["claimed_by", "claimed_at"])

                email_address = EmailAddress.objects.create(
                    user=user,
                    email=user.email,
                    primary=True,
                    verified=False,
                )
        except Exception:
            logger.exception("Error during claim registration")
            messages.error(request, "Something went wrong. Please try again.")
            return redirect("claim")

        request.session.pop("claim_code", None)

        # The address must be verified before logging in. The account exists by
        # now and the code is spent, so a failing mail provider mustn't turn
        # into an error page: the user can ask for the email again.
        try:
            email_address.send_confirmation(request)
        except Exception:
            logger.exception("Could not send the verification email after signup")
            messages.warning(
                request,
                "Your account was created, but we couldn't send the verification "
                "email. Please request a new one here in a few minutes.",
            )
            return redirect("resend_verification")

        messages.info(
            request,
            "Account created! Please check your email and click the verification "
            "link before logging in. If you can't find it, also check the spam folder.",
        )
        return redirect("login")


class MyInvitesView(LoginRequiredMixin, View):
    def _get_filter_and_codes(self, request):
        now = timezone.now()
        active_filter = request.GET.get("filter", "all")
        qs = ClaimCode.objects.filter(created_by=request.user).order_by("-created_at")

        if active_filter == "active":
            qs = qs.filter(claimed_at__isnull=True, expires_at__gt=now)
        elif active_filter == "claimed":
            qs = qs.filter(claimed_at__isnull=False)
        else:
            # Hide expired, unclaimed codes from all view
            qs = qs.exclude(claimed_at__isnull=True, expires_at__lte=now)

        return active_filter, qs

    def _can_generate(self, user):
        now = timezone.now()
        return not ClaimCode.objects.filter(
            created_by=user,
            created_at__year=now.year,
            created_at__month=now.month,
        ).exists()

    def get(self, request):
        active_filter, codes = self._get_filter_and_codes(request)
        context = {
            "codes": codes,
            "active_filter": active_filter,
            "can_generate": self._can_generate(request.user),
            "batch_size": settings.CLAIM_CODES_PER_BATCH,
            "expiry_days": settings.CLAIM_CODE_EXPIRY_DAYS,
        }

        if request.headers.get("HX-Request"):
            return render(
                request, "accounts/partials/invite_list_results.html", context
            )
        return render(request, "accounts/my_invites.html", context)

    @transaction.atomic
    def post(self, request):
        # Lock the user's row, so a double submit waits here and then sees the
        # first request's batch.
        User.objects.select_for_update().get(pk=request.user.pk)
        if not self._can_generate(request.user):
            messages.warning(
                request,
                "You have already generated invite codes this month. "
                "Your allowance resets on the 1st of next month.",
            )
            return redirect("my_invites")

        batch_size = settings.CLAIM_CODES_PER_BATCH
        expires_at = timezone.now() + timedelta(days=settings.CLAIM_CODE_EXPIRY_DAYS)

        codes = []
        max_retries = batch_size * 10
        attempts = 0
        while len(codes) < batch_size and attempts < max_retries:
            attempts += 1
            code = generate_claim_code()
            try:
                with transaction.atomic():
                    ClaimCode.objects.create(
                        code=code,
                        expires_at=expires_at,
                        created_by=request.user,
                    )
                codes.append(code)
            except IntegrityError:
                continue

        messages.success(request, f"Generated {len(codes)} invite codes.")
        return redirect("my_invites")
