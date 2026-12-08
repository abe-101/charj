from djstripe.models import Customer

from charj.users.models import User
from charj.users.tests.factories import UserFactory


def test_user_get_absolute_url(user: User):
    assert user.get_absolute_url() == f"/users/{user.pk}/"


def test_stripe_customer_is_named_after_the_user(db, mock_stripe_api):
    user = UserFactory(name="Ada Lovelace")

    Customer.get_or_create(subscriber=user)

    [create_call] = [
        call
        for call in mock_stripe_api.calls
        if call.request.method == "POST" and call.request.url.endswith("/v1/customers")
    ]
    assert "name=Ada+Lovelace" in create_call.request.body
