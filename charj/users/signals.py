import logging
from typing import Any

import stripe
from allauth.account.signals import user_signed_up
from django.conf import settings
from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver
from django.http import HttpRequest
from djstripe.models import Customer

from charj.analytics import track

from .models import User

logger = logging.getLogger(__name__)

stripe.api_key = settings.STRIPE_SECRET_KEY


@receiver(signal=user_logged_in)
def create_stripe_customer(
    sender: Any,
    request: HttpRequest,
    user: User,
    **kwargs: dict[str, Any],
) -> None:
    customers = Customer.objects.filter(email=user.email)
    for customer in customers:
        if not customer.subscriber:
            logger.warning(
                "Orphaned Stripe customer attached to user",
                extra={
                    "customer_id": customer.id,
                },
            )
            customer.subscriber = user
            customer.save()
    if not customers:
        customer, created = Customer.get_or_create(subscriber=user)
        if created:
            logger.info(
                "Stripe customer created with trial subscription",
                extra={
                    "customer_id": customer.id,
                },
            )


@receiver(signal=user_signed_up)
def track_sign_up(
    sender: Any,
    request: HttpRequest,
    user: User,
    **kwargs: dict[str, Any],
) -> None:
    track(user, "user_signed_up")
