import json
from datetime import UTC
from datetime import datetime
from http import HTTPStatus

import pytest
import responses
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import HttpResponse
from django.test import RequestFactory
from django.urls import reverse
from djstripe.models import Customer
from djstripe.models import PaymentMethod
from djstripe.models import Plan
from djstripe.models import Price
from djstripe.models import Product
from djstripe.models import Subscription
from djstripe.models import SubscriptionItem

from charj.cards.pricing_service import InvalidPricingParametersError
from charj.cards.pricing_service import PricingError
from charj.cards.pricing_service import format_frequency_display
from charj.cards.pricing_service import format_price_display
from charj.cards.pricing_service import generate_lookup_key
from charj.cards.pricing_service import get_or_create_price
from charj.cards.pricing_service import validate_pricing_parameters
from charj.cards.services import CardDisplay
from charj.cards.services import get_user_cards
from charj.cards.views import GENERIC_ADD_CARD_ERROR
from charj.cards.views import add_card_view
from charj.cards.views import create_customer_portal_session_view
from charj.cards.views import create_setup_intent_view
from charj.cards.views import create_subscription_view
from charj.cards.views import dashboard_view
from charj.tests.fixtures import stripe_responses as stripe_fixtures
from charj.users.models import User
from charj.users.tests.factories import UserFactory
from config.logging import RequestContextMiddleware

pytestmark = pytest.mark.django_db


class TestDashboardView:
    """Tests for the dashboard view."""

    def test_authenticated_user_can_access(self, user: User, rf: RequestFactory):
        """Authenticated users should be able to access the dashboard."""
        request = rf.get("/fake-url/")
        request.user = user
        response = dashboard_view(request)
        assert response.status_code == HTTPStatus.OK

    def test_unauthenticated_user_redirected(self, client):
        """Unauthenticated users should be redirected to login."""
        response = client.get("/cards/")
        assert response.status_code == HTTPStatus.FOUND
        assert "/accounts/login/" in response.url


class TestCustomerPortalSessionView:
    """Tests for the customer portal session view."""

    def test_creates_portal_session_and_redirects(
        self,
        user: User,
        rf: RequestFactory,
    ):
        """Should create Customer Portal session and redirect to Stripe."""
        request = rf.get("/fake-url/")
        request.user = user
        # Mock build_absolute_uri
        request.build_absolute_uri = lambda x: f"http://testserver{x}"

        response = create_customer_portal_session_view(request)

        assert response.status_code == HTTPStatus.FOUND
        # Should redirect to Stripe billing portal
        assert "billing.stripe.com" in response.url

    def test_requires_authentication(self, rf: RequestFactory, client):
        """Unauthenticated users should be redirected to login."""
        response = client.get("/cards/customer-portal/")
        assert response.status_code == HTTPStatus.FOUND
        assert "/accounts/login/" in response.url


class TestAddCardView:
    """Tests for the add card page view."""

    def test_authenticated_user_can_access(self, user: User, rf: RequestFactory):
        """Authenticated users should be able to access the add card page."""
        request = rf.get("/fake-url/")
        request.user = user
        response = add_card_view(request)
        assert response.status_code == HTTPStatus.OK

    def test_card_form_loads_no_analytics(self, user: User, client, settings):
        settings.POSTHOG_API_KEY = "phc_test"
        client.force_login(user)

        add_card = client.get("/cards/add/").content.decode()
        dashboard = client.get("/cards/").content.decode()

        assert "googletagmanager.com" in dashboard
        assert "posthog.init" in dashboard
        assert "googletagmanager.com" not in add_card
        assert "posthog.init" not in add_card

    @pytest.mark.parametrize("path", ["/", "/how-it-works/", "/pricing/", "/guides/"])
    def test_marketing_pages_load_analytics(self, client, settings, path):
        settings.POSTHOG_API_KEY = "phc_test"

        page = client.get(path).content.decode()

        assert "googletagmanager.com" in page
        assert "posthog.init" in page

    def test_no_analytics_without_a_posthog_key(self, client):
        page = client.get("/").content.decode()

        assert "googletagmanager.com" not in page
        assert "posthog.init" not in page

    def test_inline_scripts_carry_the_csp_nonce(self, user: User, client):
        client.force_login(user)

        response = client.get("/cards/add/")

        policy = response.headers["Content-Security-Policy-Report-Only"]
        nonce = policy.split("'nonce-")[1].split("'")[0]
        assert f'<script nonce="{nonce}">' in response.content.decode()

    def test_unauthenticated_user_redirected(self, client):
        """Unauthenticated users should be redirected to login."""
        response = client.get("/cards/add/")
        assert response.status_code == HTTPStatus.FOUND
        assert "/accounts/login/" in response.url

    def test_default_minimum_is_fifty_cents(self, user: User, rf: RequestFactory):
        """The page context should advertise the $0.50 minimum by default.

        Marketing promises a $0.50 minimum, so the default config (no
        STRIPE_MIN_AMOUNT_CENTS override) must propagate 50 cents to the
        frontend pricing config and the displayed minimum.
        """
        request = rf.get("/fake-url/")
        request.user = user
        response = add_card_view(request)
        assert response.context_data["pricing_config"]["minAmountCents"] == 50  # noqa: PLR2004
        assert response.context_data["min_amount_dollars"] == 0.50  # noqa: PLR2004

    def test_default_schedule_is_one_dollar_every_six_months(
        self,
        user: User,
        rf: RequestFactory,
    ):
        """The marketing pages recommend $1 every six months."""
        request = rf.get("/fake-url/")
        request.user = user
        config = add_card_view(request).context_data["pricing_config"]
        assert config["defaultAmountCents"] == 100  # noqa: PLR2004
        assert config["defaultInterval"] == "month"
        assert config["defaultIntervalCount"] == 6  # noqa: PLR2004


class TestCreateSetupIntentView:
    """Tests for the SetupIntent creation API endpoint."""

    def test_creates_setup_intent_successfully(self, user: User, rf: RequestFactory):
        """Should create SetupIntent and return client_secret."""
        request = rf.post("/fake-url/")
        request.user = user
        response = create_setup_intent_view(request)
        assert response.status_code == HTTPStatus.OK
        data = json.loads(response.content)
        assert "clientSecret" in data
        assert data["clientSecret"].startswith("seti_test_")

    def test_refuses_new_card_at_the_account_limit(
        self,
        user: User,
        rf: RequestFactory,
        settings,
        mock_stripe_api,
    ):
        settings.CARDS_MAX_ACTIVE_PER_ACCOUNT = 1
        customer, _ = Customer.get_or_create(subscriber=user)
        _subscribe(customer, "pm_first", 100, "year", 1)

        request = rf.post("/fake-url/")
        request.user = user
        response = create_setup_intent_view(request)

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert json.loads(response.content)["error"] == (
            "You've reached the limit of 1 active cards per account."
        )
        assert not [
            call
            for call in mock_stripe_api.calls
            if "setup_intents" in call.request.url
        ]

    def test_canceled_cards_do_not_count_toward_the_limit(
        self,
        user: User,
        rf: RequestFactory,
        settings,
    ):
        settings.CARDS_MAX_ACTIVE_PER_ACCOUNT = 1
        customer, _ = Customer.get_or_create(subscriber=user)
        subscription = _subscribe(customer, "pm_old", 100, "year", 1)
        subscription.stripe_data = {**subscription.stripe_data, "status": "canceled"}
        subscription.save()

        request = rf.post("/fake-url/")
        request.user = user
        response = create_setup_intent_view(request)

        assert response.status_code == HTTPStatus.OK

    def test_requires_authentication(self, rf: RequestFactory):
        """Unauthenticated requests should be rejected."""
        request = rf.post("/fake-url/")
        request.user = AnonymousUser()
        response = create_setup_intent_view(request)
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        data = json.loads(response.content)
        assert "error" in data

    def test_requires_post_method(self, user: User, rf: RequestFactory):
        """GET requests should be rejected."""
        request = rf.get("/fake-url/")
        request.user = user
        response = create_setup_intent_view(request)
        assert response.status_code == HTTPStatus.METHOD_NOT_ALLOWED


class TestCreateSubscriptionView:
    """Tests for the subscription creation API endpoint."""

    def test_creates_subscription_successfully(
        self,
        user: User,
        rf: RequestFactory,
        settings,
    ):
        """Should create subscription with valid payment method."""
        # Now uses dynamic pricing via STRIPE_PRODUCT_ID
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        # Create customer first (normally done by SetupIntent view)
        Customer.get_or_create(subscriber=user)

        request = rf.post(
            "/fake-url/",
            data=json.dumps({"payment_method_id": "pm_test_123"}),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)
        assert response.status_code == HTTPStatus.OK
        data = json.loads(response.content)
        assert data["success"] is True
        assert "subscription_id" in data

    def test_dashboard_confirms_the_new_card(self, client, user: User, settings):
        """After adding a card, the dashboard says what was charged and when next."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        Customer.get_or_create(subscriber=user)
        client.force_login(user)

        client.post(
            reverse("cards:create_subscription"),
            data=json.dumps(
                {
                    "payment_method_id": "pm_test_123",
                    "amount_cents": 100,
                    "interval": "month",
                    "interval_count": 6,
                },
            ),
            content_type="application/json",
        )
        response = client.get(reverse("cards:dashboard"))

        assert (
            "Card added. We charged $1 today. The next charge is on December 24, 2026."
            in response.content.decode()
        )

    def test_adding_a_card_is_tracked(
        self,
        client,
        user: User,
        settings,
        monkeypatch,
    ):
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        settings.POSTHOG_API_KEY = "phc_test"
        captured = []
        monkeypatch.setattr(
            "charj.analytics.posthog.capture",
            lambda event, **kwargs: captured.append((event, kwargs)),
        )
        Customer.get_or_create(subscriber=user)
        client.force_login(user)

        client.post(
            reverse("cards:create_subscription"),
            data=json.dumps(
                {
                    "payment_method_id": "pm_test_123",
                    "amount_cents": 100,
                    "interval": "month",
                    "interval_count": 6,
                },
            ),
            content_type="application/json",
        )

        assert captured == [
            (
                "card_added",
                {
                    "distinct_id": str(user.id),
                    "properties": {
                        "amount_cents": 100,
                        "interval": "month",
                        "interval_count": 6,
                    },
                },
            ),
        ]

    def test_repeat_submit_reuses_idempotency_key(
        self,
        user: User,
        rf: RequestFactory,
        settings,
        mock_stripe_api,
    ):
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        Customer.get_or_create(subscriber=user)

        for _ in range(2):
            request = rf.post(
                "/fake-url/",
                data=json.dumps({"payment_method_id": "pm_test_123"}),
                content_type="application/json",
            )
            request.user = user
            create_subscription_view(request)

        keys = [
            call.request.headers["Idempotency-Key"]
            for call in mock_stripe_api.calls
            if call.request.url == "https://api.stripe.com/v1/subscriptions"
        ]
        assert keys == [f"subscription-{user.id}-pm_test_123"] * 2

    def test_declined_first_charge_does_not_leave_a_subscription(
        self,
        user: User,
        rf: RequestFactory,
        settings,
        mock_stripe_api,
    ):
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        Customer.get_or_create(subscriber=user)

        request = rf.post(
            "/fake-url/",
            data=json.dumps({"payment_method_id": "pm_test_123"}),
            content_type="application/json",
        )
        request.user = user
        create_subscription_view(request)

        [create_call] = [
            call
            for call in mock_stripe_api.calls
            if call.request.url == "https://api.stripe.com/v1/subscriptions"
        ]
        assert "payment_behavior=error_if_incomplete" in create_call.request.body

    def test_requires_authentication(self, rf: RequestFactory):
        """Unauthenticated requests should be rejected."""
        request = rf.post(
            "/fake-url/",
            data=json.dumps({"payment_method_id": "pm_test_123"}),
            content_type="application/json",
        )
        request.user = AnonymousUser()
        response = create_subscription_view(request)
        assert response.status_code == HTTPStatus.UNAUTHORIZED

    def test_validates_payment_method_id_required(self, user: User, rf: RequestFactory):
        """Should reject requests without payment_method_id."""
        request = rf.post(
            "/fake-url/",
            data=json.dumps({}),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)
        assert response.status_code == HTTPStatus.BAD_REQUEST
        data = json.loads(response.content)
        assert "payment_method_id" in data["error"]

    def test_rejects_when_product_id_not_configured(
        self,
        user: User,
        rf: RequestFactory,
        settings,
    ):
        """Should reject requests when STRIPE_PRODUCT_ID not configured."""
        settings.STRIPE_PRODUCT_ID = ""
        # Create customer first (normally done by SetupIntent view)
        Customer.get_or_create(subscriber=user)

        request = rf.post(
            "/fake-url/",
            data=json.dumps({"payment_method_id": "pm_test_123"}),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)
        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        data = json.loads(response.content)
        assert data["error"] == GENERIC_ADD_CARD_ERROR

    def test_hides_stripe_error_details(
        self,
        user: User,
        rf: RequestFactory,
        settings,
        mock_stripe_api,
    ):
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        Customer.get_or_create(subscriber=user)
        mock_stripe_api.replace(
            responses.POST,
            "https://api.stripe.com/v1/subscriptions",
            json={
                "error": {
                    "type": "invalid_request_error",
                    "message": "No such price: 'price_internal_detail'",
                },
            },
            status=400,
        )

        request = rf.post(
            "/fake-url/",
            data=json.dumps({"payment_method_id": "pm_test_123"}),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)

        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        assert json.loads(response.content)["error"] == GENERIC_ADD_CARD_ERROR

    def test_shows_card_decline_reason(
        self,
        user: User,
        rf: RequestFactory,
        settings,
        mock_stripe_api,
    ):
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        Customer.get_or_create(subscriber=user)
        mock_stripe_api.replace(
            responses.POST,
            "https://api.stripe.com/v1/subscriptions",
            json={
                "error": {
                    "type": "card_error",
                    "code": "card_declined",
                    "message": "Your card has insufficient funds.",
                },
            },
            status=402,
        )

        request = rf.post(
            "/fake-url/",
            data=json.dumps({"payment_method_id": "pm_test_123"}),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)

        assert response.status_code == HTTPStatus.PAYMENT_REQUIRED
        assert json.loads(response.content)["error"] == (
            "Your card has insufficient funds."
        )

    def test_requires_post_method(self, user: User, rf: RequestFactory):
        """GET requests should be rejected."""
        request = rf.get("/fake-url/")
        request.user = user
        response = create_subscription_view(request)
        assert response.status_code == HTTPStatus.METHOD_NOT_ALLOWED


class TestCardDisplayService:
    """Tests for the card display service layer."""

    def test_get_user_cards_returns_empty_list_when_no_cards(
        self,
        user: User,
    ):
        """Should return empty list when user has no payment methods."""
        cards = get_user_cards(user)
        assert cards == []

    def test_get_user_cards_returns_card_display_objects(
        self,
        user: User,
    ):
        """Should return CardDisplay objects with correct primitive data."""
        # Create customer and payment method
        customer, _ = Customer.get_or_create(subscriber=user)

        # Create a test payment method with stripe_data
        PaymentMethod.objects.create(
            id="pm_test_123",
            customer=customer,
            livemode=False,
            stripe_data={
                "id": "pm_test_123",
                "type": "card",
                "card": {
                    "brand": "visa",
                    "last4": "4242",
                    "exp_month": 12,
                    "exp_year": 2030,
                },
            },
        )

        cards = get_user_cards(user)

        assert len(cards) == 1
        card = cards[0]
        assert isinstance(card, CardDisplay)
        assert card.payment_method_id == "pm_test_123"
        assert card.brand == "visa"
        assert card.last4 == "4242"
        assert card.exp_month == 12  # noqa: PLR2004
        assert card.exp_year == 2030  # noqa: PLR2004

    def test_card_display_is_pure_data(
        self,
        user: User,
    ):
        """CardDisplay should contain only primitives, no Django models."""
        # Create customer and payment method
        customer, _ = Customer.get_or_create(subscriber=user)

        PaymentMethod.objects.create(
            id="pm_test_456",
            customer=customer,
            livemode=False,
            stripe_data={
                "id": "pm_test_456",
                "type": "card",
                "card": {
                    "brand": "mastercard",
                    "last4": "5555",
                    "exp_month": 6,
                    "exp_year": 2029,
                },
            },
        )

        cards = get_user_cards(user)
        card = cards[0]

        # Verify all fields are primitives
        assert isinstance(card.payment_method_id, str)
        assert isinstance(card.brand, str)
        assert isinstance(card.last4, str)
        assert isinstance(card.exp_month, int)
        assert isinstance(card.exp_year, int)
        assert isinstance(card.is_default, bool)
        assert card.subscription_status is None or isinstance(
            card.subscription_status,
            str,
        )
        assert card.subscription_id is None or isinstance(card.subscription_id, str)

    def test_card_display_properties(self):
        """Test has_subscription and is_active properties."""
        # Card with active subscription
        card_with_active = CardDisplay(
            payment_method_id="pm_1",
            brand="visa",
            brand_image="visa.png",
            last4="4242",
            exp_month=12,
            exp_year=2030,
            is_default=False,
            subscription_status="active",
            subscription_id="sub_123",
        )
        assert card_with_active.has_subscription is True
        assert card_with_active.is_active is True

        # Card without subscription
        card_without_sub = CardDisplay(
            payment_method_id="pm_2",
            brand="mastercard",
            brand_image="mastercard.png",
            last4="5555",
            exp_month=6,
            exp_year=2029,
            is_default=False,
        )
        assert card_without_sub.has_subscription is False
        assert card_without_sub.is_active is False

        # Card with canceled subscription
        card_canceled = CardDisplay(
            payment_method_id="pm_3",
            brand="amex",
            brand_image="amex.png",
            last4="1234",
            exp_month=3,
            exp_year=2028,
            is_default=False,
            subscription_status="canceled",
            subscription_id="sub_456",
        )
        assert card_canceled.has_subscription is True
        assert card_canceled.is_active is False


class TestDashboardViewWithCards:
    """Tests for dashboard view with card display functionality."""

    def test_context_includes_cards_data(
        self,
        user: User,
        rf: RequestFactory,
    ):
        """Dashboard should include cards_data in context."""
        request = rf.get("/fake-url/")
        request.user = user
        response = dashboard_view(request)

        assert response.status_code == HTTPStatus.OK
        assert "cards_data" in response.context_data
        assert "has_cards" in response.context_data

    def test_empty_state_when_no_cards(
        self,
        user: User,
        rf: RequestFactory,
    ):
        """Should show empty state when user has no cards."""
        request = rf.get("/fake-url/")
        request.user = user
        response = dashboard_view(request)

        assert response.status_code == HTTPStatus.OK
        assert response.context_data["has_cards"] is False
        assert len(response.context_data["cards_data"]) == 0

    def test_displays_payment_methods(
        self,
        user: User,
        rf: RequestFactory,
    ):
        """Should display payment methods when they exist."""
        # Create customer and payment method
        customer, _ = Customer.get_or_create(subscriber=user)

        PaymentMethod.objects.create(
            id="pm_test_789",
            customer=customer,
            livemode=False,
            stripe_data={
                "id": "pm_test_789",
                "type": "card",
                "card": {
                    "brand": "visa",
                    "last4": "9999",
                    "exp_month": 9,
                    "exp_year": 2031,
                },
            },
        )

        request = rf.get("/fake-url/")
        request.user = user
        response = dashboard_view(request)

        assert response.status_code == HTTPStatus.OK
        assert response.context_data["has_cards"] is True
        assert len(response.context_data["cards_data"]) == 1
        card = response.context_data["cards_data"][0]
        assert card.brand == "visa"
        assert card.last4 == "9999"


def _add_card(customer, pm_id, last4="4242"):
    return PaymentMethod.objects.create(
        id=pm_id,
        customer=customer,
        livemode=False,
        stripe_data={
            "id": pm_id,
            "type": "card",
            "card": {
                "brand": "visa",
                "last4": last4,
                "exp_month": 12,
                "exp_year": 2030,
            },
        },
    )


def _subscribe(customer, pm_id, amount_cents, interval, interval_count):
    sub_id = f"sub_{pm_id}"
    product, _ = Product.objects.get_or_create(
        id="prod_test_123",
        defaults={"name": "Keep-alive", "livemode": False},
    )
    recurring = {"interval": interval, "interval_count": interval_count}
    price = Price.objects.create(
        id=f"price_{sub_id}",
        product=product,
        active=True,
        currency="usd",
        livemode=False,
        stripe_data={
            "id": f"price_{sub_id}",
            "unit_amount": amount_cents,
            "recurring": recurring,
        },
    )
    plan = Plan.objects.create(id=f"price_{sub_id}", livemode=False)
    stripe_data = {
        **stripe_fixtures.SUBSCRIPTION_RESPONSE,
        "id": sub_id,
        "default_payment_method": pm_id,
    }
    subscription = Subscription.objects.create(
        id=sub_id,
        customer=customer,
        livemode=False,
        stripe_data=stripe_data,
    )
    SubscriptionItem.objects.create(
        id=f"si_{sub_id}",
        subscription=subscription,
        plan=plan,
        price=price,
        livemode=False,
        stripe_data=stripe_fixtures.SUBSCRIPTION_RESPONSE["items"]["data"][0],
    )
    return subscription


class TestGetUserCardsSubscriptions:
    """Each card on the dashboard shows the subscription billing it."""

    def test_card_shows_its_subscription_and_price(self, user: User):
        customer, _ = Customer.get_or_create(subscriber=user)
        _add_card(customer, "pm_monthly")
        _subscribe(customer, "pm_monthly", 500, "month", 3)

        [card] = get_user_cards(user)

        assert card.subscription_id == "sub_pm_monthly"
        assert card.subscription_status == "active"
        assert card.subscription_price_display == "$5 every 3 months"
        assert card.next_billing_date == datetime(2026, 12, 24, 3, 9, 4, tzinfo=UTC)

    def test_each_card_gets_only_its_own_subscription(self, user: User):
        customer, _ = Customer.get_or_create(subscriber=user)
        _add_card(customer, "pm_yearly", last4="1111")
        _add_card(customer, "pm_unbilled", last4="2222")
        _subscribe(customer, "pm_yearly", 100, "year", 1)

        cards = {card.last4: card for card in get_user_cards(user)}

        assert cards["1111"].subscription_id == "sub_pm_yearly"
        assert cards["1111"].subscription_price_display == "$1/year"
        assert cards["2222"].subscription_id is None
        assert cards["2222"].subscription_status is None
        assert cards["2222"].subscription_price_display is None


class TestDashboardCardStates:
    """The dashboard tells customers which cards need them."""

    def test_card_expiring_before_next_charge_needs_attention(self, user: User):
        customer, _ = Customer.get_or_create(subscriber=user)
        card = _add_card(customer, "pm_expiring")
        card.stripe_data["card"].update({"exp_month": 11, "exp_year": 2026})
        card.save()
        _subscribe(customer, "pm_expiring", 100, "month", 6)

        [display] = get_user_cards(user)

        assert display.expires_before_next_charge
        assert display.needs_attention

    def test_card_added_twice_is_flagged(self, user: User):
        customer, _ = Customer.get_or_create(subscriber=user)
        for pm_id in ("pm_first", "pm_second"):
            card = _add_card(customer, pm_id)
            card.stripe_data["card"]["fingerprint"] = "same-card"
            card.save()
            _subscribe(customer, pm_id, 100, "year", 1)

        cards = get_user_cards(user)

        assert all(card.added_more_than_once for card in cards)

    def test_yearly_cost_counts_charges_per_year(self, user: User):
        customer, _ = Customer.get_or_create(subscriber=user)
        _add_card(customer, "pm_six_months")
        _subscribe(customer, "pm_six_months", 100, "month", 6)

        [card] = get_user_cards(user)

        assert card.yearly_cost_cents == 200  # noqa: PLR2004

    def test_declined_card_is_listed_first(self, user: User, client):
        customer, _ = Customer.get_or_create(subscriber=user)
        _add_card(customer, "pm_fine", last4="1111")
        _subscribe(customer, "pm_fine", 100, "year", 1)
        _add_card(customer, "pm_declined", last4="2222")
        declined = _subscribe(customer, "pm_declined", 100, "year", 1)
        declined.stripe_data["status"] = "past_due"
        declined.save()
        client.force_login(user)

        response = client.get(reverse("cards:dashboard"))

        last4s = [card.last4 for card in response.context["cards_data"]]
        assert last4s == ["2222", "1111"]
        assert "The last charge was declined" in response.content.decode()


class TestStopCharges:
    """Stopping a card's charges opens Stripe's cancel page for that card."""

    def test_opens_cancel_flow_for_own_subscription(
        self,
        user: User,
        client,
        mock_stripe_api,
    ):
        customer, _ = Customer.get_or_create(subscriber=user)
        _add_card(customer, "pm_mine")
        _subscribe(customer, "pm_mine", 100, "year", 1)
        client.force_login(user)

        response = client.get(reverse("cards:stop_charges", args=["sub_pm_mine"]))

        assert "billing.stripe.com" in response.url
        [portal_call] = [
            call
            for call in mock_stripe_api.calls
            if "billing_portal/sessions" in call.request.url
        ]
        body = portal_call.request.body
        assert "flow_data[type]=subscription_cancel" in body
        assert "flow_data[subscription_cancel][subscription]=sub_pm_mine" in body

    def test_another_customers_subscription_is_not_found(
        self,
        user: User,
        client,
        mock_stripe_api,
    ):
        Customer.get_or_create(subscriber=user)
        client.force_login(user)

        response = client.get(reverse("cards:stop_charges", args=["sub_not_mine"]))

        assert response.status_code == HTTPStatus.NOT_FOUND
        assert not [
            call
            for call in mock_stripe_api.calls
            if "billing_portal/sessions" in call.request.url
        ]


class TestPricingServiceValidation:
    """Tests for pricing service validation functions."""

    def test_validate_pricing_parameters_valid(self, settings):
        """Valid parameters should not raise exceptions."""
        settings.STRIPE_MIN_AMOUNT_CENTS = 50
        # No exception means validation passed
        validate_pricing_parameters(100, "year", 1)
        validate_pricing_parameters(50, "month", 1)  # Minimum amount
        validate_pricing_parameters(100000, "week", 36)  # Max amount and interval count
        validate_pricing_parameters(500, "day", 7)

    def test_validate_pricing_parameters_amount_too_low(self, settings):
        """Amount below minimum should raise error."""
        settings.STRIPE_MIN_AMOUNT_CENTS = 50
        with pytest.raises(InvalidPricingParametersError) as exc_info:
            validate_pricing_parameters(49, "year", 1)
        assert "at least 50 cents" in str(exc_info.value)

    def test_default_minimum_accepts_fifty_cents(self):
        """The default config (no override) must accept the advertised $0.50."""
        validate_pricing_parameters(50, "year", 1)

    def test_default_minimum_rejects_below_fifty_cents(self):
        """The default config (no override) must reject amounts below $0.50."""
        with pytest.raises(InvalidPricingParametersError) as exc_info:
            validate_pricing_parameters(49, "year", 1)
        assert "at least 50 cents" in str(exc_info.value)

    def test_validate_pricing_parameters_amount_too_high(self, settings):
        """Amount above maximum should raise error."""
        settings.STRIPE_MAX_AMOUNT_CENTS = 100000
        with pytest.raises(InvalidPricingParametersError) as exc_info:
            validate_pricing_parameters(100001, "year", 1)
        assert "cannot exceed" in str(exc_info.value)

    def test_validate_pricing_parameters_invalid_interval(self, settings):
        """Invalid interval should raise error."""
        settings.STRIPE_ALLOWED_INTERVALS = ["day", "week", "month", "year"]
        with pytest.raises(InvalidPricingParametersError) as exc_info:
            validate_pricing_parameters(100, "biweekly", 1)
        assert "Invalid interval" in str(exc_info.value)

    def test_validate_pricing_parameters_interval_count_zero(self):
        """Interval count of 0 should raise error."""
        with pytest.raises(InvalidPricingParametersError) as exc_info:
            validate_pricing_parameters(100, "year", 0)
        assert "at least 1" in str(exc_info.value)

    def test_validate_pricing_parameters_interval_count_negative(self):
        """Negative interval count should raise error."""
        with pytest.raises(InvalidPricingParametersError) as exc_info:
            validate_pricing_parameters(100, "year", -1)
        assert "at least 1" in str(exc_info.value)

    def test_validate_pricing_parameters_interval_count_too_high(self, settings):
        """Interval count above maximum should raise error."""
        settings.STRIPE_MAX_INTERVAL_COUNT = 36
        with pytest.raises(InvalidPricingParametersError) as exc_info:
            validate_pricing_parameters(100, "year", 37)
        assert "cannot exceed 36" in str(exc_info.value)

    def test_validate_pricing_parameters_more_than_three_years(self):
        """Stripe rejects yearly prices more than three years apart."""
        validate_pricing_parameters(100, "year", 3)
        with pytest.raises(InvalidPricingParametersError) as exc_info:
            validate_pricing_parameters(100, "year", 4)
        assert "three years" in str(exc_info.value)


class TestPricingServiceLookupKey:
    """Tests for lookup key generation."""

    def test_generate_lookup_key_basic(self):
        """Generate correct lookup key format."""
        assert generate_lookup_key(100, "year", 1) == "year_1_100"
        assert generate_lookup_key(500, "month", 1) == "month_1_500"
        assert generate_lookup_key(1000, "week", 2) == "week_2_1000"
        assert generate_lookup_key(50, "day", 7) == "day_7_50"

    def test_generate_lookup_key_large_values(self):
        """Lookup keys work with large values."""
        assert generate_lookup_key(100000, "month", 36) == "month_36_100000"


class TestPricingServiceFormatting:
    """Tests for display formatting functions."""

    def test_format_price_display_whole_dollars(self):
        """Whole dollar amounts should not show cents."""
        assert format_price_display(100) == "$1"
        assert format_price_display(500) == "$5"
        assert format_price_display(10000) == "$100"

    def test_format_price_display_with_cents(self):
        """Non-whole dollar amounts should show cents."""
        assert format_price_display(50) == "$0.50"
        assert format_price_display(199) == "$1.99"
        assert format_price_display(1550) == "$15.50"

    def test_format_frequency_display_single_interval(self):
        """Single interval counts show friendly names."""
        assert format_frequency_display("day", 1) == "daily"
        assert format_frequency_display("week", 1) == "weekly"
        assert format_frequency_display("month", 1) == "monthly"
        assert format_frequency_display("year", 1) == "yearly"

    def test_format_frequency_display_multiple_intervals(self):
        """Multiple interval counts show 'every X intervals'."""
        assert format_frequency_display("day", 7) == "every 7 days"
        assert format_frequency_display("week", 2) == "every 2 weeks"
        assert format_frequency_display("month", 3) == "every 3 months"
        assert format_frequency_display("year", 2) == "every 2 years"


class TestGetOrCreatePrice:
    """Tests for the main get_or_create_price function."""

    def test_creates_new_price_when_not_cached(self, settings, db):
        """Should create new price via Stripe API when not in cache."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        price_id = get_or_create_price(100, "year", 1)
        assert price_id == "price_test_dynamic"

    def test_rejects_invalid_parameters(self, settings):
        """Should reject invalid pricing parameters."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        with pytest.raises(InvalidPricingParametersError):
            get_or_create_price(10, "year", 1)  # Below minimum

    def test_raises_error_when_product_id_not_configured(self, settings, db):
        """Should raise error when STRIPE_PRODUCT_ID not set."""
        settings.STRIPE_PRODUCT_ID = ""
        with pytest.raises(PricingError) as exc_info:
            get_or_create_price(100, "year", 1)
        assert "STRIPE_PRODUCT_ID not configured" in str(exc_info.value)


class TestCardDisplayPriceProperties:
    """Tests for CardDisplay price-related properties."""

    def test_subscription_amount_display_whole_dollar(self):
        """Whole dollar amounts display without cents."""
        card = CardDisplay(
            payment_method_id="pm_1",
            brand="visa",
            brand_image="visa.png",
            last4="4242",
            exp_month=12,
            exp_year=2030,
            is_default=False,
            subscription_amount_cents=100,
        )
        assert card.subscription_amount_display == "$1"

    def test_subscription_amount_display_with_cents(self):
        """Non-whole dollar amounts display with cents."""
        card = CardDisplay(
            payment_method_id="pm_1",
            brand="visa",
            brand_image="visa.png",
            last4="4242",
            exp_month=12,
            exp_year=2030,
            is_default=False,
            subscription_amount_cents=550,
        )
        assert card.subscription_amount_display == "$5.50"

    def test_subscription_amount_display_none(self):
        """None amount returns None display."""
        card = CardDisplay(
            payment_method_id="pm_1",
            brand="visa",
            brand_image="visa.png",
            last4="4242",
            exp_month=12,
            exp_year=2030,
            is_default=False,
        )
        assert card.subscription_amount_display is None

    def test_subscription_frequency_display_monthly(self):
        """Monthly interval displays correctly."""
        card = CardDisplay(
            payment_method_id="pm_1",
            brand="visa",
            brand_image="visa.png",
            last4="4242",
            exp_month=12,
            exp_year=2030,
            is_default=False,
            subscription_interval="month",
            subscription_interval_count=1,
        )
        assert card.subscription_frequency_display == "monthly"

    def test_subscription_frequency_display_every_3_months(self):
        """Multiple intervals display correctly."""
        card = CardDisplay(
            payment_method_id="pm_1",
            brand="visa",
            brand_image="visa.png",
            last4="4242",
            exp_month=12,
            exp_year=2030,
            is_default=False,
            subscription_interval="month",
            subscription_interval_count=3,
        )
        assert card.subscription_frequency_display == "every 3 months"

    def test_subscription_price_display_combined(self):
        """Combined price and frequency display correctly."""
        card = CardDisplay(
            payment_method_id="pm_1",
            brand="visa",
            brand_image="visa.png",
            last4="4242",
            exp_month=12,
            exp_year=2030,
            is_default=False,
            subscription_amount_cents=500,
            subscription_interval="month",
            subscription_interval_count=1,
        )
        assert card.subscription_price_display == "$5/month"

    def test_subscription_price_display_every_3_months(self):
        """Combined price with multiple intervals."""
        card = CardDisplay(
            payment_method_id="pm_1",
            brand="visa",
            brand_image="visa.png",
            last4="4242",
            exp_month=12,
            exp_year=2030,
            is_default=False,
            subscription_amount_cents=1000,
            subscription_interval="month",
            subscription_interval_count=3,
        )
        assert card.subscription_price_display == "$10 every 3 months"


class TestCreateSubscriptionViewWithCustomPricing:
    """Tests for subscription creation with custom pricing parameters."""

    def test_creates_subscription_with_default_pricing(
        self,
        user: User,
        rf: RequestFactory,
        settings,
    ):
        """Should create subscription with default $1/year when no pricing params."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        Customer.get_or_create(subscriber=user)

        request = rf.post(
            "/fake-url/",
            data=json.dumps({"payment_method_id": "pm_test_123"}),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)
        assert response.status_code == HTTPStatus.OK
        data = json.loads(response.content)
        assert data["success"] is True

    def test_creates_subscription_with_custom_amount(
        self,
        user: User,
        rf: RequestFactory,
        settings,
    ):
        """Should create subscription with custom amount."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        Customer.get_or_create(subscriber=user)

        request = rf.post(
            "/fake-url/",
            data=json.dumps(
                {
                    "payment_method_id": "pm_test_123",
                    "amount_cents": 500,
                    "interval": "month",
                    "interval_count": 1,
                },
            ),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)
        assert response.status_code == HTTPStatus.OK
        data = json.loads(response.content)
        assert data["success"] is True

    def test_rejects_invalid_amount(
        self,
        user: User,
        rf: RequestFactory,
        settings,
    ):
        """Should reject subscription with invalid amount."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        settings.STRIPE_MIN_AMOUNT_CENTS = 50
        Customer.get_or_create(subscriber=user)

        request = rf.post(
            "/fake-url/",
            data=json.dumps(
                {
                    "payment_method_id": "pm_test_123",
                    "amount_cents": 10,  # Below minimum
                    "interval": "year",
                    "interval_count": 1,
                },
            ),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)
        assert response.status_code == HTTPStatus.BAD_REQUEST
        data = json.loads(response.content)
        assert "at least" in data["error"]

    def test_rejects_invalid_interval(
        self,
        user: User,
        rf: RequestFactory,
        settings,
    ):
        """Should reject subscription with invalid interval."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        Customer.get_or_create(subscriber=user)

        request = rf.post(
            "/fake-url/",
            data=json.dumps(
                {
                    "payment_method_id": "pm_test_123",
                    "amount_cents": 100,
                    "interval": "biweekly",  # Invalid
                    "interval_count": 1,
                },
            ),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)
        assert response.status_code == HTTPStatus.BAD_REQUEST
        data = json.loads(response.content)
        assert "Invalid interval" in data["error"]

    def test_cleans_up_payment_method_on_pricing_error(
        self,
        user: User,
        rf: RequestFactory,
        settings,
        mock_stripe_api,
    ):
        """Should detach payment method when pricing validation fails."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        settings.STRIPE_MIN_AMOUNT_CENTS = 50
        Customer.get_or_create(subscriber=user)

        request = rf.post(
            "/fake-url/",
            data=json.dumps(
                {
                    "payment_method_id": "pm_test_123",
                    "amount_cents": 10,  # Below minimum - will fail
                    "interval": "year",
                    "interval_count": 1,
                },
            ),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)

        # Should fail with bad request
        assert response.status_code == HTTPStatus.BAD_REQUEST

        # Check that detach was called (via mock_stripe_api)
        detach_calls = [
            call for call in mock_stripe_api.calls if "detach" in call.request.url
        ]
        assert len(detach_calls) == 1

    def test_rejects_non_integer_amount(
        self,
        user: User,
        rf: RequestFactory,
        settings,
    ):
        """Should reject subscription with non-integer amount."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        Customer.get_or_create(subscriber=user)

        request = rf.post(
            "/fake-url/",
            data=json.dumps(
                {
                    "payment_method_id": "pm_test_123",
                    "amount_cents": "not_a_number",
                    "interval": "year",
                    "interval_count": 1,
                },
            ),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)
        assert response.status_code == HTTPStatus.BAD_REQUEST
        data = json.loads(response.content)
        assert "must be integers" in data["error"]

    def test_rejects_non_integer_interval_count(
        self,
        user: User,
        rf: RequestFactory,
        settings,
    ):
        """Should reject subscription with non-integer interval_count."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        Customer.get_or_create(subscriber=user)

        request = rf.post(
            "/fake-url/",
            data=json.dumps(
                {
                    "payment_method_id": "pm_test_123",
                    "amount_cents": 100,
                    "interval": "year",
                    "interval_count": "not_a_number",
                },
            ),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)
        assert response.status_code == HTTPStatus.BAD_REQUEST
        data = json.loads(response.content)
        assert "must be integers" in data["error"]

    def test_rejects_invalid_json(
        self,
        user: User,
        rf: RequestFactory,
    ):
        """Should reject request with invalid JSON body."""
        request = rf.post(
            "/fake-url/",
            data="not valid json",
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)
        assert response.status_code == HTTPStatus.BAD_REQUEST
        data = json.loads(response.content)
        assert "Invalid JSON" in data["error"]

    def test_handles_all_interval_types(
        self,
        user: User,
        rf: RequestFactory,
        settings,
    ):
        """Should accept all valid interval types."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        Customer.get_or_create(subscriber=user)

        for interval in ["day", "week", "month", "year"]:
            request = rf.post(
                "/fake-url/",
                data=json.dumps(
                    {
                        "payment_method_id": "pm_test_123",
                        "amount_cents": 100,
                        "interval": interval,
                        "interval_count": 1,
                    },
                ),
                content_type="application/json",
            )
            request.user = user
            response = create_subscription_view(request)
            assert response.status_code == HTTPStatus.OK, f"Failed: {interval}"


class TestPricingServiceTieredLookup:
    """Tests for the tiered price lookup strategy."""

    def test_finds_price_in_local_cache(self, settings, db):
        """Should return cached price from local database (Tier 1)."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"

        # Create product first
        product = Product.objects.create(
            id="prod_test_123",
            livemode=False,
            name="Test Product",
        )

        # Create a cached price with matching lookup_key
        Price.objects.create(
            id="price_cached_123",
            lookup_key="year_1_100",
            active=True,
            livemode=False,
            currency="usd",
            product=product,
            stripe_data={
                "id": "price_cached_123",
                "unit_amount": 100,
                "currency": "usd",
                "recurring": {
                    "interval": "year",
                    "interval_count": 1,
                },
            },
        )

        price_id = get_or_create_price(100, "year", 1)
        assert price_id == "price_cached_123"

    def test_boundary_min_amount(self, settings, db):
        """Should accept exact minimum amount."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        settings.STRIPE_MIN_AMOUNT_CENTS = 100
        # Should not raise
        price_id = get_or_create_price(100, "year", 1)
        assert price_id is not None

    def test_boundary_max_amount(self, settings, db):
        """Should accept exact maximum amount."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        settings.STRIPE_MAX_AMOUNT_CENTS = 100000
        # Should not raise
        price_id = get_or_create_price(100000, "year", 1)
        assert price_id is not None

    def test_boundary_max_interval_count(self, settings, db):
        """Should accept exact maximum interval count."""
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        settings.STRIPE_MAX_INTERVAL_COUNT = 36
        # Should not raise
        price_id = get_or_create_price(100, "month", 36)
        assert price_id is not None


def _detach_calls(mock_stripe_api):
    return [call for call in mock_stripe_api.calls if "detach" in call.request.url]


class TestCreateSubscriptionPaymentMethodOwnership:
    """A card is only cleaned up when it belongs to the requesting customer."""

    def test_leaves_other_customers_payment_method_alone(
        self,
        user: User,
        rf: RequestFactory,
        settings,
        mock_stripe_api,
    ):
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        Customer.get_or_create(subscriber=user)
        mock_stripe_api.add(
            responses.GET,
            "https://api.stripe.com/v1/payment_methods/pm_someone_else",
            json={
                "id": "pm_someone_else",
                "object": "payment_method",
                "customer": "cus_someone_else",
                "type": "card",
            },
            status=200,
        )

        request = rf.post(
            "/fake-url/",
            data=json.dumps(
                {"payment_method_id": "pm_someone_else", "amount_cents": "nope"},
            ),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)

        assert response.status_code == HTTPStatus.FORBIDDEN
        assert _detach_calls(mock_stripe_api) == []

    def test_no_cleanup_without_a_customer(
        self,
        user: User,
        rf: RequestFactory,
        mock_stripe_api,
    ):
        request = rf.post(
            "/fake-url/",
            data=json.dumps({"payment_method_id": "pm_test_123"}),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)

        assert response.status_code == HTTPStatus.NOT_FOUND
        assert _detach_calls(mock_stripe_api) == []

    def test_cleans_up_own_payment_method_on_bad_amount(
        self,
        user: User,
        rf: RequestFactory,
        mock_stripe_api,
    ):
        Customer.get_or_create(subscriber=user)
        request = rf.post(
            "/fake-url/",
            data=json.dumps(
                {"payment_method_id": "pm_test_123", "amount_cents": "nope"},
            ),
            content_type="application/json",
        )
        request.user = user
        response = create_subscription_view(request)

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert len(_detach_calls(mock_stripe_api)) == 1


class TestCardEndpointThrottling:
    """The card endpoints allow a limited number of requests per hour."""

    def test_setup_intent_is_throttled(self, user: User, rf: RequestFactory, settings):
        settings.CARDS_MAX_REQUESTS_PER_HOUR = 2

        statuses = []
        for _ in range(3):
            request = rf.post("/fake-url/")
            request.user = user
            statuses.append(create_setup_intent_view(request).status_code)

        assert statuses == [
            HTTPStatus.OK,
            HTTPStatus.OK,
            HTTPStatus.TOO_MANY_REQUESTS,
        ]

    def test_subscription_is_throttled(
        self,
        user: User,
        rf: RequestFactory,
        settings,
        mock_stripe_api,
    ):
        settings.CARDS_MAX_REQUESTS_PER_HOUR = 1
        settings.STRIPE_PRODUCT_ID = "prod_test_123"
        Customer.get_or_create(subscriber=user)

        statuses = []
        for _ in range(2):
            request = rf.post(
                "/fake-url/",
                data=json.dumps({"payment_method_id": "pm_test_123"}),
                content_type="application/json",
            )
            request.user = user
            statuses.append(create_subscription_view(request).status_code)

        assert statuses == [HTTPStatus.OK, HTTPStatus.TOO_MANY_REQUESTS]
        assert _detach_calls(mock_stripe_api) == []

    def test_limit_is_per_user(self, user: User, rf: RequestFactory, settings):
        settings.CARDS_MAX_REQUESTS_PER_HOUR = 1
        requesters: list[User] = [user, UserFactory.create()]

        for requester in requesters:
            request = rf.post("/fake-url/")
            request.user = requester
            assert create_setup_intent_view(request).status_code == HTTPStatus.OK


class TestRequestContextMiddleware:
    def test_does_not_create_session_for_anonymous_visitor(self, rf: RequestFactory):
        request = rf.get("/")
        SessionMiddleware(lambda r: HttpResponse()).process_request(request)
        request.user = AnonymousUser()

        response = RequestContextMiddleware(lambda r: HttpResponse("ok"))(request)

        assert response.status_code == HTTPStatus.OK
        assert request.session.session_key is None
