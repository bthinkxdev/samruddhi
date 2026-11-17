"""
Thin wrapper around the official Twilio SDK for WhatsApp messaging.

"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional, Sequence

from twilio.base.exceptions import TwilioException, TwilioRestException
from twilio.http.http_client import TwilioHttpClient
from twilio.rest import Client

from whatsapp import conf
from whatsapp.exceptions import WhatsAppAPIError, WhatsAppNotConfigured, WhatsAppRetryableError

logger = logging.getLogger(__name__)


def _as_whatsapp(number: str) -> str:
    """
    Format a number as Twilio's required ``whatsapp:+<E.164>``.

    Our own stored numbers (``WhatsAppMessage.phone``, via normalize_phone)
    are digits-only with no leading "+" — add it back here, at the one place
    that actually talks to Twilio, rather than carrying "+" through storage.
    """
    number = (number or "").strip()
    if number.startswith("whatsapp:"):
        return number
    number = number.lstrip("+")
    return f"whatsapp:+{number}"


class TwilioClient:
    """Sends WhatsApp messages through one Twilio WhatsApp-enabled number."""

    def __init__(
        self,
        *,
        account_sid: Optional[str] = None,
        auth_token: Optional[str] = None,
        whatsapp_number: Optional[str] = None,
        timeout: Optional[int] = None,
        client: Optional[Client] = None,
    ) -> None:
        self.account_sid = account_sid if account_sid is not None else conf.account_sid()
        self.auth_token = auth_token if auth_token is not None else conf.auth_token()
        self.whatsapp_number = (
            whatsapp_number if whatsapp_number is not None else conf.whatsapp_number()
        )
        self.timeout = timeout or conf.request_timeout()
        if not (self.account_sid and self.auth_token and self.whatsapp_number):
            raise WhatsAppNotConfigured(
                "TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and TWILIO_WHATSAPP_NUMBER must be set."
            )
        self._client = client or Client(
            self.account_sid,
            self.auth_token,
            http_client=TwilioHttpClient(timeout=self.timeout),
        )

    # ------------------------------------------------------------------ #
    # Payload builders (also used to store request_payload in logs)
    # ------------------------------------------------------------------ #

    def build_template_payload(
        self,
        *,
        to: str,
        template_id: str,
        body_params: Sequence[str] = (),
        button_url_param: Optional[str] = None,
    ) -> dict[str, Any]:
        # Twilio fills every Content Template placeholder — body variables and a
        # dynamic URL-button suffix alike — from one {"1": ..., "2": ...} map,
        # numbered in the same order the admin configured them in.
        params = [str(p) for p in body_params]
        if button_url_param:
            params = [*params, str(button_url_param)]
        content_variables = {str(i + 1): value for i, value in enumerate(params)}
        return {
            "from_": _as_whatsapp(self.whatsapp_number),
            "to": _as_whatsapp(to),
            "content_sid": template_id,
            "content_variables": json.dumps(content_variables),
        }

    def build_text_payload(self, *, to: str, text: str) -> dict[str, Any]:
        return {
            "from_": _as_whatsapp(self.whatsapp_number),
            "to": _as_whatsapp(to),
            "body": text,
        }

    # ------------------------------------------------------------------ #
    # Sender
    # ------------------------------------------------------------------ #

    def send_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Send a prepared payload via the Twilio Messages API. Returns a dict with ``sid``."""
        try:
            message = self._client.messages.create(**payload)
        except TwilioRestException as exc:
            exc_class = (
                WhatsAppRetryableError
                if exc.status == 429 or exc.status >= 500
                else WhatsAppAPIError
            )
            logger.warning("Twilio API error status=%s code=%s message=%s", exc.status, exc.code, exc.msg)
            raise exc_class(exc.msg, code=exc.code, status_code=exc.status, payload={"uri": exc.uri}) from exc
        except TwilioException as exc:
            # network/connection-level failure — no HTTP status to inspect, always retryable.
            raise WhatsAppRetryableError(f"Network error calling Twilio API: {exc}") from exc

        return {"sid": message.sid, "status": message.status}

    def send_template(self, **kwargs: Any) -> dict[str, Any]:
        return self.send_payload(self.build_template_payload(**kwargs))

    def send_text(self, **kwargs: Any) -> dict[str, Any]:
        return self.send_payload(self.build_text_payload(**kwargs))


def extract_message_id(response_data: dict[str, Any]) -> str:
    """Twilio's message SID (used to correlate later webhook events)."""
    return response_data.get("sid") or ""
