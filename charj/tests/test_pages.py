import re

import pytest
from django.contrib.staticfiles import finders
from django.urls import reverse

pytestmark = pytest.mark.django_db

LANDING_PAGES = ["home", "pricing", "about"]


@pytest.mark.parametrize("page", LANDING_PAGES)
def test_share_image_points_at_a_real_file(client, page):
    html = client.get(reverse(page)).content.decode()

    match = re.search(
        r'<meta property="og:image"\s+content="https://charj\.cc([^"]+)"',
        html,
    )

    assert match
    static_path = match.group(1).removeprefix("/static/")
    assert finders.find(static_path)


def test_sitemap_lists_the_landing_pages(client):
    xml = client.get("/sitemap.xml").content.decode()

    for page in LANDING_PAGES:
        assert f"{reverse(page)}</loc>" in xml
