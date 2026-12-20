"""Celery tasks for the payments app."""

from __future__ import annotations

from celery import shared_task
from django.core.management import call_command


@shared_task(name="payments.tasks.recover_stripe_orders")
def recover_stripe_orders_task() -> None:
    """
    Beat task: confirm Stripe checkouts that were paid but never confirmed.

    Third safety net behind the browser return view and the Stripe webhook —
    reconciles any still-pending order against Stripe's own record.
    """
    call_command("recover_stripe_orders")
