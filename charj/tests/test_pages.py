import json
import re
from http import HTTPStatus

import pytest
from django.contrib.staticfiles import finders
from django.urls import reverse

from config.guides import GUIDES

pytestmark = pytest.mark.django_db

LANDING_PAGES = [
    "home",
    "how_it_works",
    "pricing",
    "guides",
    *[f"guide-{guide['slug']}" for guide in GUIDES],
]


def json_ld_blocks(html):
    return [
        json.loads(block)
        for block in re.findall(
            r'<script type="application/ld\+json">(.*?)</script>',
            html,
            flags=re.DOTALL,
        )
    ]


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


@pytest.mark.parametrize("guide", GUIDES, ids=lambda guide: guide["slug"])
def test_each_guide_shares_its_own_card(client, guide):
    html = client.get(reverse(f"guide-{guide['slug']}")).content.decode()

    assert f"/static/images/og/guides/{guide['slug']}.png" in html


@pytest.mark.parametrize("page", LANDING_PAGES)
def test_structured_data_names_the_organization_once(client, page):
    html = client.get(reverse(page)).content.decode()

    blocks = json_ld_blocks(html)

    assert [b["@type"] for b in blocks].count("Organization") == 1


def test_sitemap_lists_the_landing_pages(client):
    xml = client.get("/sitemap.xml").content.decode()

    for page in LANDING_PAGES:
        assert f"{reverse(page)}</loc>" in xml


@pytest.mark.parametrize("page", ["home", "pricing"])
def test_faq_structured_data_matches_the_visible_questions(client, page):
    html = client.get(reverse(page)).content.decode()

    faq = next(b for b in json_ld_blocks(html) if b["@type"] == "FAQPage")
    visible = re.findall(r"<summary>(.*?)</summary>", html)

    assert [q["name"] for q in faq["mainEntity"]] == visible


def test_old_about_page_redirects_permanently(client):
    response = client.get("/about/")

    assert response.status_code == HTTPStatus.MOVED_PERMANENTLY
    assert response.url == reverse("how_it_works")


@pytest.mark.parametrize("guide", GUIDES, ids=lambda guide: guide["slug"])
def test_guide_is_described_as_an_article(client, guide):
    html = client.get(reverse(f"guide-{guide['slug']}")).content.decode()

    article = next(b for b in json_ld_blocks(html) if b["@type"] == "Article")

    assert article["headline"] == guide["title"]
    assert article["datePublished"] == guide["published"].isoformat()


def test_guides_index_links_every_guide(client):
    html = client.get(reverse("guides")).content.decode()

    for guide in GUIDES:
        assert f'href="{reverse(f"guide-{guide['slug']}")}"' in html
