import json
import logging
from datetime import UTC
from datetime import datetime

import stripe
from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.http import Http404
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.dateformat import format as format_date
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView
from djstripe.models import Customer
from djstripe.models import Subscription

from charj.analytics import track
from charj.cards.pricing_service import InvalidPricingParametersError
from charj.cards.pricing_service import PricingError
from charj.cards.pricing_service import format_price_display
from charj.cards.pricing_service import get_or_create_price
from charj.cards.services import get_user_cards

logger = logging.getLogger(__name__)

GENERIC_ADD_CARD_ERROR = "We couldn't add your card. Please try again."
stripe.api_key = settings.STRIPE_SECRET_KEY

THROTTLE_WINDOW_SECONDS = 60 * 60


def _too_many_requests(user_id: int, action: str) -> bool:
    """Count this request and report whether the user is over the hourly limit."""
    limit = getattr(settings, "CARDS_MAX_REQUESTS_PER_HOUR", 100)
    key = f"cards:throttle:{action}:{user_id}"
    cache.add(key, 0, THROTTLE_WINDOW_SECONDS)
    try:
        count = cache.incr(key)
    except ValueError:
        # Key expired between add() and incr(); start a fresh window.
        cache.set(key, 1, THROTTLE_WINDOW_SECONDS)
        count = 1
    # A cache outage yields no count; let the request through in that case.
    return isinstance(count, int) and count > limit


def _throttled_response() -> JsonResponse:
    return JsonResponse(
        {"error": "Too many attempts. Please try again in a little while."},
        status=429,
    )


class DashboardView(TemplateView):
    """Dashboard showing card management options."""

    template_name = "cards/dashboard.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        cards_data = sorted(
            get_user_cards(self.request.user),
            key=lambda card: not card.needs_attention,
        )
        context["cards_data"] = cards_data
        context["has_cards"] = len(cards_data) > 0
        context["active_count"] = sum(card.is_active for card in cards_data)
        context["yearly_cost"] = format_price_display(
            sum(card.yearly_cost_cents for card in cards_data),
        )
        logger.info(
            "Dashboard data loaded",
            extra={"card_count": len(cards_data), "has_cards": len(cards_data) > 0},
        )
        return context


dashboard_view = DashboardView.as_view()


def create_customer_portal_session_view(request, subscription_id=None):
    """Redirect to the Stripe Customer Portal, or to its cancel page for one card."""
    if (
        subscription_id
        and not Subscription.objects.filter(
            id=subscription_id,
            customer__subscriber=request.user,
        ).exists()
    ):
        raise Http404

    try:
        customer, _ = Customer.get_or_create(subscriber=request.user)

        flow_data = None
        if subscription_id:
            flow_data = {
                "type": "subscription_cancel",
                "subscription_cancel": {"subscription": subscription_id},
            }

        session = stripe.billing_portal.Session.create(
            customer=customer.id,
            return_url=request.build_absolute_uri(reverse("cards:dashboard")),
            flow_data=flow_data,
        )

        logger.info(
            "Customer Portal session created",
            extra={
                "customer_id": customer.id,
                "user_id": request.user.id,
                "session_id": session.id,
            },
        )

        return redirect(session.url)

    except stripe.error.StripeError:
        logger.exception(
            "Stripe error creating Customer Portal session",
            extra={"user_id": request.user.id},
        )
        # Redirect back to dashboard with error (could add message framework)
        return redirect("cards:dashboard")
    except Exception:
        logger.exception(
            "Unexpected error creating Customer Portal session",
            extra={"user_id": request.user.id},
        )
        return redirect("cards:dashboard")


class AddCardView(TemplateView):
    """Render the add card form page with Stripe Elements."""

    template_name = "cards/add_card.html"

    def get_context_data(self, **kwargs):
        logger.info("Add card page accessed")
        context = super().get_context_data(**kwargs)
        context["stripe_public_key"] = settings.STRIPE_PUBLIC_KEY
        # Pricing configuration for frontend
        min_amount_cents = getattr(settings, "STRIPE_MIN_AMOUNT_CENTS", 50)
        max_amount_cents = getattr(settings, "STRIPE_MAX_AMOUNT_CENTS", 100000)
        max_interval_count = getattr(settings, "STRIPE_MAX_INTERVAL_COUNT", 36)

        # For template display
        context["min_amount_dollars"] = min_amount_cents / 100
        context["max_interval_count"] = max_interval_count

        # JSON config for JavaScript (uses json_script template tag)
        context["pricing_config"] = {
            "minAmountCents": min_amount_cents,
            "maxAmountCents": max_amount_cents,
            "maxIntervalCount": max_interval_count,
            "defaultAmountCents": 100,
            "defaultInterval": "month",
            "defaultIntervalCount": 6,
        }
        return context


add_card_view = AddCardView.as_view()


@require_POST
def create_setup_intent_view(request):
    """Create a Stripe SetupIntent for collecting payment method."""
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Authentication required"}, status=401)

    if _too_many_requests(request.user.id, "setup_intent"):
        return _throttled_response()

    try:
        customer, _ = Customer.get_or_create(subscriber=request.user)

        active_cards = customer.subscriptions.exclude(
            stripe_data__status__in=["canceled", "incomplete_expired"],
        ).count()
        if active_cards >= settings.CARDS_MAX_ACTIVE_PER_ACCOUNT:
            limit = settings.CARDS_MAX_ACTIVE_PER_ACCOUNT
            message = f"You've reached the limit of {limit} active cards per account."
            return JsonResponse({"error": message}, status=400)

        setup_intent = stripe.SetupIntent.create(
            customer=customer.id,
            payment_method_types=["card"],
            metadata={
                "user_id": request.user.id,
                "user_email": request.user.email,
            },
        )

        logger.info(
            "SetupIntent created",
            extra={
                "setup_intent_id": setup_intent.id,
                "customer_id": customer.id,
                "user_id": request.user.id,
            },
        )

        return JsonResponse({"clientSecret": setup_intent.client_secret})

    except stripe.error.StripeError:
        logger.exception(
            "Stripe error creating SetupIntent",
            extra={"user_id": request.user.id},
        )
        return JsonResponse(
            {"error": "Failed to initialize payment method setup"},
            status=500,
        )
    except Exception:
        logger.exception(
            "Unexpected error creating SetupIntent",
            extra={"user_id": request.user.id},
        )
        return JsonResponse({"error": "An unexpected error occurred"}, status=500)


def _cleanup_payment_method(payment_method_id: str | None, user_id: int) -> None:
    """
    Detach a payment method from the customer to clean up after failed subscription.

    Args:
        payment_method_id: The Stripe payment method ID to detach (no-op if None)
        user_id: The user ID for logging purposes
    """
    if not payment_method_id:
        return
    try:
        stripe.PaymentMethod.detach(payment_method_id)
        logger.info(
            "Payment method detached after subscription failure",
            extra={
                "payment_method_id": payment_method_id,
                "user_id": user_id,
            },
        )
    except stripe.error.StripeError:
        logger.warning(
            "Failed to detach payment method after subscription failure",
            exc_info=True,
            extra={
                "payment_method_id": payment_method_id,
                "user_id": user_id,
            },
        )


@require_POST
def create_subscription_view(request):  # noqa: PLR0911, PLR0912, PLR0915, C901
    """Create subscription with custom pricing after payment method is confirmed."""
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Authentication required"}, status=401)

    if _too_many_requests(request.user.id, "subscription"):
        return _throttled_response()

    # Only set once we know the card belongs to this customer, so the failure
    # paths below never detach a payment method that isn't ours to detach.
    payment_method_id = None

    try:
        data = json.loads(request.body)
        requested_payment_method_id = data.get("payment_method_id")

        if not requested_payment_method_id:
            return JsonResponse({"error": "payment_method_id is required"}, status=400)

        try:
            customer = Customer.objects.get(subscriber=request.user)
        except Customer.DoesNotExist:
            logger.exception(
                "Customer not found for user",
                extra={"user_id": request.user.id},
            )
            return JsonResponse(
                {"error": "Customer account not found"},
                status=404,
            )

        # Verify payment method belongs to this customer
        payment_method = stripe.PaymentMethod.retrieve(requested_payment_method_id)
        if payment_method.customer != customer.id:
            logger.warning(
                "Payment method customer mismatch",
                extra={
                    "payment_method_id": requested_payment_method_id,
                    "pm_customer": payment_method.customer,
                    "expected_customer": customer.id,
                    "user_id": request.user.id,
                },
            )
            return JsonResponse({"error": "Invalid payment method"}, status=403)
        payment_method_id = requested_payment_method_id

        # Extract pricing parameters with defaults ($1/year)
        amount_cents = data.get("amount_cents", 100)
        interval = data.get("interval", "year")
        interval_count = data.get("interval_count", 1)

        # Validate types
        try:
            amount_cents = int(amount_cents)
            interval_count = int(interval_count)
        except (TypeError, ValueError):
            _cleanup_payment_method(payment_method_id, request.user.id)
            return JsonResponse(
                {"error": "amount_cents and interval_count must be integers"},
                status=400,
            )

        # Get or create price for the requested parameters
        try:
            price_id = get_or_create_price(
                amount_cents=amount_cents,
                interval=interval,
                interval_count=interval_count,
            )
        except InvalidPricingParametersError as e:
            logger.warning(
                "Invalid pricing parameters",
                extra={
                    "user_id": request.user.id,
                    "amount_cents": amount_cents,
                    "interval": interval,
                    "interval_count": interval_count,
                    "error": str(e),
                },
            )
            _cleanup_payment_method(payment_method_id, request.user.id)
            return JsonResponse({"error": str(e)}, status=400)
        except PricingError:
            logger.exception(
                "Pricing service error",
                extra={
                    "user_id": request.user.id,
                    "amount_cents": amount_cents,
                    "interval": interval,
                    "interval_count": interval_count,
                },
            )
            _cleanup_payment_method(payment_method_id, request.user.id)
            return JsonResponse({"error": GENERIC_ADD_CARD_ERROR}, status=500)

        # Create subscription with dynamic price
        subscription = stripe.Subscription.create(
            customer=customer.id,
            items=[{"price": price_id}],
            default_payment_method=payment_method_id,
            payment_behavior="error_if_incomplete",
            metadata={
                "user_id": request.user.id,
                "user_email": request.user.email,
                "payment_method_id": payment_method_id,
                "amount_cents": str(amount_cents),
                "interval": interval,
                "interval_count": str(interval_count),
            },
            idempotency_key=f"subscription-{request.user.id}-{payment_method_id}",
        )

        logger.info(
            "Subscription created successfully",
            extra={
                "subscription_id": subscription.id,
                "customer_id": customer.id,
                "payment_method_id": payment_method_id,
                "user_id": request.user.id,
                "price_id": price_id,
                "amount_cents": amount_cents,
                "interval": interval,
                "interval_count": interval_count,
            },
        )

        confirmation = (
            f"Card added. We charged {format_price_display(amount_cents)} today."
        )
        period_end = subscription["items"]["data"][0].get("current_period_end")
        if period_end:
            next_charge = datetime.fromtimestamp(period_end, tz=UTC)
            confirmation += (
                f" The next charge is on {format_date(next_charge, 'F j, Y')}."
            )
        messages.success(request, confirmation, fail_silently=True)
        track(
            request.user,
            "card_added",
            {
                "amount_cents": amount_cents,
                "interval": interval,
                "interval_count": interval_count,
            },
        )

        return JsonResponse(
            {
                "success": True,
                "subscription_id": subscription.id,
                "status": subscription.status,
            },
        )

    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    except stripe.error.StripeError as e:
        logger.exception(
            "Stripe error creating subscription",
            extra={"user_id": request.user.id},
        )
        _cleanup_payment_method(payment_method_id, request.user.id)
        if isinstance(e, stripe.error.CardError):
            return JsonResponse({"error": e.user_message}, status=402)
        return JsonResponse({"error": GENERIC_ADD_CARD_ERROR}, status=500)
    except Exception:
        logger.exception(
            "Unexpected error creating subscription",
            extra={"user_id": request.user.id},
        )
        _cleanup_payment_method(payment_method_id, request.user.id)
        return JsonResponse({"error": "An unexpected error occurred"}, status=500)
