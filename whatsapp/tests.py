"""Tests for the WhatsApp integration — the Twilio API is always mocked."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings
from django.urls import reverse
from twilio.base.exceptions import TwilioRestException
from twilio.request_validator import RequestValidator

from accounts.services import register_customer_email
from cart.models import Cart, CartItem
from catalog.models import Collection, Product
from checkout.services import create_checkout_session, place_order
from core.models import Currency
from whatsapp.client import TwilioClient
from whatsapp.exceptions import InvalidPhoneNumber, WhatsAppAPIError, WhatsAppRetryableError
from whatsapp.models import MessageDirection, MessageStatus, WhatsAppMessage, WhatsAppTemplate
from whatsapp.services import (
    deliver_message,
    normalize_phone,
    process_webhook_payload,
    queue_order_event,
)

AUTH_TOKEN = "test-auth-token"
WA_SETTINGS = dict(
    WHATSAPP_ENABLED=True,
    TWILIO_ACCOUNT_SID="ACtest000000000000000000000000000",
    TWILIO_AUTH_TOKEN=AUTH_TOKEN,
    TWILIO_WHATSAPP_NUMBER="+971500000001",
)


class PhoneNormalisationTests(TestCase):
    def test_formats(self) -> None:
        self.assertEqual(normalize_phone("+971-50-987-6543"), "971509876543")
        self.assertEqual(normalize_phone("971509876543"), "971509876543")
        self.assertEqual(normalize_phone("0044 7700 900123"), "447700900123")

    def test_ten_digit_local_number_gets_default_country_code(self) -> None:
        # normalize_phone's auto-prepend branches assume a 10-digit local
        # number (or 11 with a leading 0) — inherited from this codebase's
        # prior India-focused tenant. A real UAE mobile number is 9 digits
        # locally (e.g. "50 987 6543"), which this does NOT currently
        # recognise — flagged separately, not fixed here (out of scope for
        # the Twilio swap). This test documents the one local-number shape
        # that does resolve correctly today.
        self.assertEqual(normalize_phone("5098765432"), "9715098765432")
        self.assertEqual(normalize_phone("05098765432"), "9715098765432")

    def test_invalid(self) -> None:
        for bad in ("", "12345", "abc"):
            with self.assertRaises(InvalidPhoneNumber):
                normalize_phone(bad)


class ClientTests(TestCase):
    def _client(self, *, create=None, side_effect=None) -> TwilioClient:
        rest_client = MagicMock()
        if side_effect is not None:
            rest_client.messages.create.side_effect = side_effect
        else:
            rest_client.messages.create.return_value = create
        return TwilioClient(
            account_sid="ACtest",
            auth_token="tok",
            whatsapp_number="+971500000001",
            client=rest_client,
        )

    def test_template_payload(self) -> None:
        client = self._client()
        payload = client.build_template_payload(
            to="971509876543",
            template_id="HXc6aecef6bcb04fb1810028c094e3bc6b",
            body_params=["Argue", "SAM-1"],
            button_url_param="AWB1",
        )
        self.assertEqual(payload["from_"], "whatsapp:+971500000001")
        self.assertEqual(payload["to"], "whatsapp:+971509876543")
        self.assertEqual(payload["content_sid"], "HXc6aecef6bcb04fb1810028c094e3bc6b")
        self.assertEqual(json.loads(payload["content_variables"]), {"1": "Argue", "2": "SAM-1", "3": "AWB1"})

    def test_text_payload_has_no_content_sid(self) -> None:
        client = self._client()
        payload = client.build_text_payload(to="971509876543", text="hi")
        self.assertNotIn("content_sid", payload)
        self.assertEqual(payload["body"], "hi")

    def test_success_returns_sid(self) -> None:
        client = self._client(create=MagicMock(sid="SMtest1", status="queued"))
        self.assertEqual(client.send_text(to="971509876543", text="hi")["sid"], "SMtest1")

    def test_permanent_error(self) -> None:
        client = self._client(
            side_effect=TwilioRestException(status=400, uri="/Messages", msg="Invalid Destination", code=21211)
        )
        with self.assertRaises(WhatsAppAPIError) as ctx:
            client.send_text(to="971509876543", text="hi")
        self.assertNotIsInstance(ctx.exception, WhatsAppRetryableError)
        self.assertEqual(str(ctx.exception), "Invalid Destination")

    def test_rate_limit_is_retryable(self) -> None:
        client = self._client(
            side_effect=TwilioRestException(status=429, uri="/Messages", msg="Too many requests")
        )
        with self.assertRaises(WhatsAppRetryableError):
            client.send_text(to="971509876543", text="hi")

    def test_server_error_is_retryable(self) -> None:
        client = self._client(
            side_effect=TwilioRestException(status=500, uri="/Messages", msg="Internal")
        )
        with self.assertRaises(WhatsAppRetryableError):
            client.send_text(to="971509876543", text="hi")


class OrderFixtureMixin:
    def make_order(self):
        currency, _ = Currency.objects.get_or_create(
            code="AED",
            defaults={"symbol": "AED", "exchange_rate_to_base": "1.00000000", "is_default": True},
        )
        self.profile = register_customer_email(
            email="wa-test@example.com", password="testpass12345", name="Argue Test"
        )
        self.profile.phone = "971509876543"
        self.profile.notify_via_whatsapp = True
        self.profile.save()
        collection = Collection.objects.create(name="WA Collection", slug="wa-collection")
        product = Product.objects.create(
            name="Test Yarn",
            slug="wa-test-yarn",
            sku="SKU-WA-1",
            base_price="500.00",
            mrp="500.00",
            purchase_price="300.00",
            stock_quantity=100,
        )
        product.collections.add(collection)
        cart = Cart.objects.create(customer_profile=self.profile, currency=currency)
        CartItem.objects.create(
            cart=cart, product=product, quantity=1, unit_price_at_add=product.base_price
        )
        session = create_checkout_session(cart=cart, customer_profile=self.profile)
        return place_order(
            checkout_session_id=session.pk,
            idempotency_key="wa-test-order-1",
            gateway_key="stripe",
            customer_profile=self.profile,
        )


@override_settings(**WA_SETTINGS)
class QueueAndDeliverTests(OrderFixtureMixin, TestCase):
    def setUp(self) -> None:
        self.order = self.make_order()
        WhatsAppTemplate.objects.create(
            event="confirmed",
            template_id="HXc6aecef6bcb04fb1810028c094e3bc6b",
            body_variables=["customer_name", "order_number", "order_items"],
        )

    @override_settings(WHATSAPP_ENABLED=False)
    def test_disabled_sends_nothing(self) -> None:
        self.assertIsNone(queue_order_event(order=self.order, event="confirmed"))
        self.assertFalse(WhatsAppMessage.objects.exists())

    def test_no_template_sends_nothing(self) -> None:
        self.assertIsNone(queue_order_event(order=self.order, event="delivered"))

    @patch("whatsapp.tasks.send_message_task.delay")
    def test_queue_is_idempotent_and_enqueues_on_commit(self, mock_delay) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            message = queue_order_event(order=self.order, event="confirmed")
            again = queue_order_event(order=self.order, event="confirmed")
        self.assertEqual(message.pk, again.pk)
        self.assertEqual(WhatsAppMessage.objects.count(), 1)
        mock_delay.assert_called_once_with(message_id=message.pk)
        self.assertEqual(message.phone, "971509876543")
        self.assertEqual(message.body_params[0], "Argue")
        self.assertEqual(message.body_params[1], self.order.order_number)
        self.assertEqual(message.body_params[2], "Test Yarn")

    def _queued(self) -> WhatsAppMessage:
        with patch("whatsapp.tasks.send_message_task.delay"):
            return queue_order_event(order=self.order, event="confirmed")

    def test_deliver_success(self) -> None:
        message = self._queued()
        client = MagicMock()
        client.build_template_payload.return_value = {"content_sid": "HX..."}
        client.send_payload.return_value = {"sid": "SM-ABC", "status": "queued"}
        deliver_message(message.pk, client=client)
        message.refresh_from_db()
        self.assertEqual(message.status, MessageStatus.SENT)
        self.assertEqual(message.provider_message_id, "SM-ABC")
        self.assertEqual(message.attempts, 1)
        # A second run (duplicate task) must not resend.
        deliver_message(message.pk, client=client)
        client.send_payload.assert_called_once()

    def test_deliver_permanent_failure(self) -> None:
        message = self._queued()
        client = MagicMock()
        client.build_template_payload.return_value = {"content_sid": "HX..."}
        client.send_payload.side_effect = WhatsAppAPIError("Invalid Destination", status_code=400)
        deliver_message(message.pk, client=client)
        message.refresh_from_db()
        self.assertEqual(message.status, MessageStatus.FAILED)
        self.assertEqual(message.error_message, "Invalid Destination")

    def test_deliver_retryable_keeps_queued(self) -> None:
        message = self._queued()
        client = MagicMock()
        client.build_template_payload.return_value = {"content_sid": "HX..."}
        client.send_payload.side_effect = WhatsAppRetryableError("timeout")
        with self.assertRaises(WhatsAppRetryableError):
            deliver_message(message.pk, client=client)
        message.refresh_from_db()
        self.assertEqual(message.status, MessageStatus.QUEUED)
        self.assertEqual(message.attempts, 1)

    @patch("whatsapp.tasks.send_message_task.delay")
    def test_notifications_task_queues_whatsapp(self, mock_delay) -> None:
        from notifications.tasks import dispatch_order_status_notification

        dispatch_order_status_notification(
            order_id=self.order.pk, old_status="placed_cod", new_status="confirmed"
        )
        self.assertTrue(
            WhatsAppMessage.objects.filter(order=self.order, event="confirmed").exists()
        )


@override_settings(**WA_SETTINGS)
class WebhookTests(OrderFixtureMixin, TestCase):
    """
    ``request.build_absolute_uri()`` on a plain Django test-client POST
    resolves to ``http://testserver<path>`` — signatures below are computed
    against that exact URL, matching what the view will reconstruct.
    """

    def setUp(self) -> None:
        self.path = reverse("whatsapp:webhook")
        self.full_url = f"http://testserver{self.path}"
        self.message = WhatsAppMessage.objects.create(
            phone="971509876543",
            template_id="t",
            status=MessageStatus.SENT,
            provider_message_id="SM-X",
        )

    def _post(self, form_data: dict, *, signature: str | None = "__auto__"):
        sig = (
            RequestValidator(AUTH_TOKEN).compute_signature(self.full_url, form_data)
            if signature == "__auto__"
            else signature
        )
        headers = {}
        if sig:
            headers["HTTP_X_TWILIO_SIGNATURE"] = sig
        return self.client.post(self.path, data=form_data, **headers)

    @staticmethod
    def _status_event(*, status: str, sid: str = "SM-X", **extra) -> dict:
        event = {"MessageSid": sid, "MessageStatus": status, "AccountSid": "ACtest"}
        event.update(extra)
        return event

    @staticmethod
    def _inbound_event(*, sid: str, from_: str, body: str) -> dict:
        return {"MessageSid": sid, "From": f"whatsapp:{from_}", "To": "whatsapp:+971500000001", "Body": body}

    def test_missing_signature_rejected(self) -> None:
        resp = self._post(self._status_event(status="delivered"), signature="")
        self.assertEqual(resp.status_code, 403)

    def test_wrong_signature_rejected(self) -> None:
        resp = self._post(self._status_event(status="delivered"), signature="not-the-real-signature")
        self.assertEqual(resp.status_code, 403)

    def test_status_progression_never_goes_backwards(self) -> None:
        for status in ("read", "delivered"):
            resp = self._post(self._status_event(status=status))
            self.assertEqual(resp.status_code, 200)
        self.message.refresh_from_db()
        self.assertEqual(self.message.status, MessageStatus.READ)
        self.assertIsNotNone(self.message.delivered_at)
        self.assertIsNotNone(self.message.read_at)

    def test_failed_status(self) -> None:
        self._post(self._status_event(status="failed", ErrorCode="63016", ErrorMessage="24 hour window expired"))
        self.message.refresh_from_db()
        self.assertEqual(self.message.status, MessageStatus.FAILED)
        self.assertEqual(self.message.error_code, "63016")
        self.assertEqual(self.message.error_message, "24 hour window expired")

    def test_undelivered_status_is_treated_as_failed(self) -> None:
        self._post(self._status_event(status="undelivered", ErrorCode="63015"))
        self.message.refresh_from_db()
        self.assertEqual(self.message.status, MessageStatus.FAILED)

    def test_queued_status_is_ignored(self) -> None:
        resp = self._post(self._status_event(status="queued"))
        self.assertEqual(resp.status_code, 200)
        self.message.refresh_from_db()
        self.assertEqual(self.message.status, MessageStatus.SENT)

    def test_inbound_stop_opts_out(self) -> None:
        self.make_order()
        payload = self._inbound_event(sid="SM-IN1", from_="+971509876543", body="STOP")
        process_webhook_payload(payload)
        process_webhook_payload(payload)  # redelivery
        self.assertEqual(
            WhatsAppMessage.objects.filter(direction=MessageDirection.INBOUND).count(), 1
        )
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.notify_via_whatsapp)

    def test_inbound_webhook_end_to_end(self) -> None:
        resp = self._post(self._inbound_event(sid="SM-IN2", from_="+971509876543", body="hello"))
        self.assertEqual(resp.status_code, 200)
        msg = WhatsAppMessage.objects.get(provider_message_id="SM-IN2")
        self.assertEqual(msg.direction, MessageDirection.INBOUND)
        self.assertEqual(msg.phone, "971509876543")
        self.assertEqual(msg.text, "hello")
