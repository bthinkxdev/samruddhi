"""
Twilio WhatsApp webhook endpoint.

Receives both delivery-status callbacks (per-send ``status_callback`` URL) and
inbound customer messages (the WhatsApp Sender's own configured webhook) at
the same URL — Twilio doesn't send a "type" discriminator, so
``process_webhook_payload`` branches on the fields present instead.

Authenticated via Twilio's own ``X-Twilio-Signature`` header (HMAC over the
full callback URL + all POST params, using the Auth Token) — stronger than a
static shared secret, and verified with Twilio's own SDK rather than a
hand-rolled check.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseForbidden, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from twilio.request_validator import RequestValidator

from whatsapp import conf
from whatsapp.services import process_webhook_payload

logger = logging.getLogger(__name__)


def _verify_signature(request: HttpRequest) -> bool:
    signature = request.headers.get("X-Twilio-Signature", "")
    token = conf.auth_token()
    if not signature:
        # Without a signature we cannot authenticate Twilio. Allow only in local DEBUG
        # (e.g. manual curl testing without real Twilio traffic).
        return bool(settings.DEBUG)
    if not token:
        return False
    url = request.build_absolute_uri()
    params = {k: v for k, v in request.POST.items()}
    return RequestValidator(token).validate(url, params, signature)


@csrf_exempt
@require_POST
def webhook(request: HttpRequest) -> HttpResponse:
    if not _verify_signature(request):
        logger.warning(
            "Twilio webhook: invalid/missing signature from %s", request.META.get("REMOTE_ADDR")
        )
        return HttpResponseForbidden("Invalid signature.")

    payload = {k: v for k, v in request.POST.items()}

    try:
        counts = process_webhook_payload(payload)
    except Exception:  # noqa: BLE001 — always 200 so Twilio doesn't hammer retries; we log it
        logger.exception("Twilio webhook processing failed")
        counts = {}
    return JsonResponse({"ok": True, **counts})
