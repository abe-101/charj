from django.contrib.sitemaps import Sitemap
from django.urls import reverse

from config.guides import GUIDES


class StaticViewSitemap(Sitemap):
    protocol = "https"

    def items(self):
        return [
            "home",
            "how_it_works",
            "pricing",
            "guides",
            *[f"guide-{guide['slug']}" for guide in GUIDES],
        ]

    def location(self, item):
        return reverse(item)
