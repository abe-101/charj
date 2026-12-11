from django.conf import settings


def allauth_settings(request):
    """Expose some settings from django-allauth in templates."""
    return {
        "ACCOUNT_ALLOW_REGISTRATION": settings.ACCOUNT_ALLOW_REGISTRATION,
    }


def analytics_settings(request):
    return {"ANALYTICS_ENABLED": bool(settings.POSTHOG_API_KEY)}
