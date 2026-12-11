"""Module for all Form Tests."""

from django.utils.translation import gettext_lazy as _

from charj.users.forms import UserAdminCreationForm
from charj.users.models import User


class TestUserAdminCreationForm:
    """
    Test class for all tests related to the UserAdminCreationForm
    """

    def test_username_validation_error_msg(self, user: User):
        """
        Tests UserAdminCreation Form's unique validator functions correctly by testing:
            1) A new user with an existing username cannot be added.
            2) Only 1 error is raised by the UserCreation Form
            3) The desired error message is raised
        """

        # The user already exists,
        # hence cannot be created.
        form = UserAdminCreationForm(
            {
                "email": user.email,
                "password1": user.password,
                "password2": user.password,
            },
        )

        assert not form.is_valid()
        assert len(form.errors) == 1
        assert "email" in form.errors
        assert form.errors["email"][0] == _("This email has already been taken.")


class TestUserSignupForm:
    def test_signup_page_has_no_inline_styles(self, client, db):
        page = client.get("/accounts/signup/").content.decode()

        assert 'class="honeypot-field' in page
        assert "style=" not in page
