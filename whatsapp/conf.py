"""
Runtime configuration for the WhatsApp integration (Twilio WhatsApp Business API).

"""

from __future__ import annotations

from django.conf import settings


def is_enabled() -> bool:
    """Master switch. When False, order events never queue a WhatsApp message."""
    return bool(getattr(settings, "WHATSAPP_ENABLED", False))


def account_sid() -> str:
    return (getattr(settings, "TWILIO_ACCOUNT_SID", "") or "").strip()


def auth_token() -> str:
    return (getattr(settings, "TWILIO_AUTH_TOKEN", "") or "").strip()


def whatsapp_number() -> str:
    """E.164 number (no ``whatsapp:`` prefix, e.g. ``+971500000000``)."""
    return (getattr(settings, "TWILIO_WHATSAPP_NUMBER", "") or "").strip()


def otp_template_id() -> str:
    from core.services import get_site_settings

    return (get_site_settings().whatsapp_otp_template_id or "").strip()


def default_country_code() -> str:
    return (getattr(settings, "WHATSAPP_DEFAULT_COUNTRY_CODE", "") or "971").strip().lstrip("+")


def request_timeout() -> int:
    return int(getattr(settings, "WHATSAPP_REQUEST_TIMEOUT", 10) or 10)


def is_configured() -> bool:
    """True when the credentials needed to *send* are present."""
    return bool(account_sid() and auth_token() and whatsapp_number())
