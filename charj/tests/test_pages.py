import pytest
from django.urls import reverse

pytestmark = pytest.mark.django_db

LANDING_PAGES = ["home", "pricing", "about"]


def test_sitemap_lists_the_landing_pages(client):
    xml = client.get("/sitemap.xml").content.decode()

    for page in LANDING_PAGES:
        assert f"{reverse(page)}</loc>" in xml
