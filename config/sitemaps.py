from django.contrib.sitemaps import Sitemap
from django.urls import reverse


class StaticViewSitemap(Sitemap):
    protocol = "https"

    def items(self):
        return ["home", "how_it_works", "pricing", "about"]

    def location(self, item):
        return reverse(item)
