import posthog
from django.conf import settings


def track(user, event, properties=None):
    if not settings.POSTHOG_API_KEY:
        return
    posthog.capture(event, distinct_id=str(user.id), properties=properties or {})
