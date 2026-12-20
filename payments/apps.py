"""Payments application configuration."""

from __future__ import annotations

from django.apps import AppConfig


class PaymentsConfig(AppConfig):
    """Django app config for payment gateway integration and transaction records."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "payments"
    verbose_name = "Payments"

    def ready(self) -> None:
        """Import signal modules when Django starts."""
        import payments.signals  # noqa: F401

        self._configure_stripe_client()

    @staticmethod
    def _configure_stripe_client() -> None:
        """
        Bound Stripe API calls well inside gunicorn's 60s worker timeout.

        The SDK defaults (80s per attempt, 2 retries) outlast it, so a slow
        Stripe response would kill the worker and show the customer a bare
        502 instead of the friendly "try again" message. Retries are safe
        because every request carries an idempotency key.
        """
        import stripe

        stripe.default_http_client = stripe.RequestsClient(timeout=15)
        stripe.max_network_retries = 1
