from allauth.account.models import EmailAddress
from django.urls import reverse
from djstripe.models import Customer

from charj.users.tests.factories import UserFactory

PASSWORD = "correct-horse-battery-staple"  # noqa: S105


def _verified_user():
    user = UserFactory(password=PASSWORD)
    EmailAddress.objects.create(
        user=user,
        email=user.email,
        verified=True,
        primary=True,
    )
    return user


def _log_in(client, user):
    return client.post(
        reverse("account_login"),
        {"login": user.email, "password": PASSWORD},
    )


def test_login_creates_stripe_customer(client, db):
    user = _verified_user()

    response = _log_in(client, user)

    assert response.status_code == 302  # noqa: PLR2004
    assert response.url == reverse("users:redirect")
    assert Customer.objects.filter(subscriber=user).exists()


def test_login_claims_orphaned_customer_with_same_email(client, db, mock_stripe_api):
    user = _verified_user()
    orphan = Customer.objects.create(
        id="cus_orphan",
        email=user.email,
        livemode=False,
        stripe_data={"id": "cus_orphan", "email": user.email},
    )

    _log_in(client, user)

    orphan.refresh_from_db()
    assert orphan.subscriber == user
    assert not [
        call
        for call in mock_stripe_api.calls
        if call.request.method == "POST" and call.request.url.endswith("/v1/customers")
    ]
