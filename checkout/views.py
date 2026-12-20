"""HTTP views for the checkout app."""

from __future__ import annotations

import logging
import re
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from accounts.selectors import get_address_by_id, get_saved_addresses
from cart.selectors import get_cart_for_request, get_cart_summary
from cart.services import get_or_create_cart
from checkout.exceptions import CheckoutSessionError
from checkout.forms import CheckoutAddressForm, CheckoutDeliveryForm, CheckoutPaymentForm
from checkout.selectors import get_checkout_session_by_id
from checkout.services import create_checkout_session, place_order, update_checkout_session
from core import meta_pixel

from payments.registry import PAYMENT_GATEWAYS
from payments.services import process_payment

logger = logging.getLogger(__name__)

#Stripe refuses a card Checkout Session below this amount in AED (min. charge)
STRIPE_MIN_CHARGE = Decimal("2.00")


def _get_checkout_cart(request: HttpRequest, create: bool = False):
    if request.GET.get("mode") == "cart":
        request.session["checkout_mode"] = "cart"
    if request.session.get("checkout_mode") == "buy_now":
        buy_now_cart_id = request.session.get("buy_now_cart_id")
        if buy_now_cart_id:
            from cart.models import Cart
            cart = Cart.objects.filter(pk=buy_now_cart_id).first()
            if cart:
                return cart
    if create:
        return get_or_create_cart(request=request)
    return get_cart_for_request(request=request)


@require_POST
def checkout_update_delivery_charge_view(request: HttpRequest) -> HttpResponse:
    """Update cart delivery charge if COD is selected and return updated summary."""
    cart = _get_checkout_cart(request=request, create=False)
    if not cart:
        return HttpResponse("")

    gateway_key = request.POST.get("gateway_key", "")
    request.session["checkout_gateway_key"] = gateway_key
    
    if gateway_key == "cod":
        from core.services import get_site_settings
        settings = get_site_settings()
        cart.delivery_charge = settings.cod_delivery_charge
    else:
        from decimal import Decimal
        cart.delivery_charge = Decimal("0.00")
        
    cart.save(update_fields=["delivery_charge", "updated_at"])

    from django.shortcuts import redirect
    return redirect("checkout:checkout")


@require_POST
def checkout_fix_stock_view(request: HttpRequest) -> HttpResponse:
    """Adjust cart items exceeding available stock to their maximum available stock."""
    cart = _get_checkout_cart(request=request, create=False)
    if not cart:
        return HttpResponse("")

    from cart.models import CartItem
    from cart.services import _resolve_unit_price

    items = CartItem.objects.filter(cart=cart).select_related("product", "variant")
    for item in items:
        max_stock = item.variant.stock_quantity if item.variant else item.product.stock_quantity
        if max_stock is None:
            max_stock = 0
        if max_stock > 0 and item.quantity > max_stock:
            user = (
                cart.customer_profile.user
                if (hasattr(cart, "customer_profile") and cart.customer_profile and cart.customer_profile.user_id)
                else None
            )
            try:
                unit_price = _resolve_unit_price(
                    product=item.product,
                    variant=item.variant,
                    user=user,
                    quantity=max_stock,
                )
            except Exception:
                unit_price = item.unit_price_at_add

            item.quantity = max_stock
            item.unit_price_at_add = unit_price
            item.save(update_fields=["quantity", "unit_price_at_add", "updated_at"])

    from django.shortcuts import redirect
    return redirect("checkout:checkout")


def _assert_order_access(request: HttpRequest, order) -> None:
    """
    Raise Http404 unless the requester actually owns ``order``.

    Same ownership check used by accounts/views.py::customer_invoice_detail —
    signed-in users must be the order's own customer; guests must be browsing
    from the same session that created the order's cart (including the
    "bn_" prefixed buy-now session variant).
    """
    if request.user.is_authenticated:
        if order.customer_profile and order.customer_profile.user != request.user:
            raise Http404("Order not found.")
    else:
        session_key = request.session.session_key
        allowed_keys = {session_key, f"bn_{session_key}"[:40]} if session_key else set()
        cart_key = order.cart.session_key if order.cart else None
        if not cart_key or cart_key not in allowed_keys:
            raise Http404("Order not found.")


def _order_contact_email(order) -> str:
    """
    Customer email to prefill on Stripe Checkout, or "" when there is no usable one.

    Stripe answers 400 to a malformed ``customer_email`` and would show the
    synthetic phone-only placeholder as if it were a real inbox, so anything
    that is not a genuine, valid address is dropped (the customer then types
    their own on Stripe's page — a payment must never fail over a prefill).
    """
    from accounts.services import is_placeholder_email

    email = ""
    if order.customer_profile and order.customer_profile.user:
        email = order.customer_profile.user.email or ""
    if not email and order.delivery_address_snapshot:
        email = order.delivery_address_snapshot.get("email", "") or ""
    email = email.strip()
    if not email or is_placeholder_email(email):
        return ""
    try:
        validate_email(email)
    except ValidationError:
        return ""
    return email


def _checkout_contact_prefill(request: HttpRequest, session) -> dict[str, str]:
    """Name/email to prefill on checkout, hiding the synthetic phone-only placeholder email."""
    from accounts.services import is_placeholder_email

    if session.customer_profile:
        user = session.customer_profile.user
    elif request.user.is_authenticated:
        user = request.user
    else:
        return {"checkout_prefill_name": "", "checkout_prefill_email": ""}
    username = "" if is_placeholder_email(user.username) else user.username
    return {
        "checkout_prefill_name": user.get_full_name() or user.first_name or username,
        "checkout_prefill_email": "" if is_placeholder_email(user.email) else user.email,
    }


@never_cache  
@require_GET
def checkout_view(request: HttpRequest) -> HttpResponse:
    """Multi-step checkout page with gift Order Preview partial."""
    cart = _get_checkout_cart(request=request, create=True)
    summary = get_cart_summary(cart=cart)
    if not summary.lines:
        #do not redirect,render the empty state in checkout.html
        pass

    if request.user.is_authenticated:
        from accounts.services import ensure_customer_profile_for_user
        profile = ensure_customer_profile_for_user(user=request.user)
    else:
        profile = None

    session = create_checkout_session(
        cart=cart,
        customer_profile=profile,
        session_key=request.session.session_key or "",
    )


    addresses = []
    if profile:
        # all saved addresses, default first - the template pre-selects the
        # first one. (Previously only the default was passed, so each new
        # checkout address appeared to replace the earlier ones.)
        addresses = list(get_saved_addresses(customer_profile=profile)["results"])
    from delivery.models import City
    active_cities = City.objects.filter(is_active=True)

    selected_gateway_key = request.session.get("checkout_gateway_key")
    if not selected_gateway_key and session.order:
        last_tx = session.order.payment_transactions.last()
        if last_tx:
            selected_gateway_key = last_tx.gateway_key

    available_gateways = {
        key: adapter for key, adapter in PAYMENT_GATEWAYS.items() if adapter.is_configured()
    }
        
    if not selected_gateway_key and available_gateways:
        selected_gateway_key = list(available_gateways.keys())[0]
        
    from core.services import get_site_settings
    settings = get_site_settings()
        
    if selected_gateway_key == "cod":
        if cart.delivery_charge != settings.cod_delivery_charge:
            cart.delivery_charge = settings.cod_delivery_charge
            cart.save(update_fields=["delivery_charge", "updated_at"])
    else:
        from decimal import Decimal
        if cart.delivery_charge != Decimal("0.00"):
            cart.delivery_charge = Decimal("0.00")
            cart.save(update_fields=["delivery_charge", "updated_at"])

    #reload summary after potential delivery charge update
    summary = get_cart_summary(cart=cart)

    from core.models import State
    INDIAN_STATES = list(State.objects.filter(is_active=True).values_list('name', flat=True))

    from marketing.selectors import has_any_active_coupons
    is_buy_now = request.session.get("checkout_mode") == "buy_now"
    mpx_events = []
    if request.GET.get("payment_cancelled") == "1" and session.order:
        #Stripe sends the browser back here on cancel — there's no client JS
        #left to hold a modal.ondismiss handler, since Checkout is hosted.
        cancel_params = meta_pixel.order_params(session.order)
        cancel_params["payment_method"] = "online"
        mpx_events.append(meta_pixel.event("PaymentCancelled", cancel_params, custom=True))
    if summary.lines:
        initiate_params = meta_pixel.lines_params(
            summary.lines, value=summary.grand_total, currency=cart.currency
        )
        initiate_params["checkout_type"] = "buy_now" if is_buy_now else "cart"
        mpx_events.append(meta_pixel.event("InitiateCheckout", initiate_params))
    return render(
        request,
        "checkout/checkout.html",
        {
            "mpx_events": mpx_events,
            "cart": cart,
            "summary": summary,
            "checkout_session": session,
            "addresses": addresses,
            "active_cities": active_cities,
            "indian_states": INDIAN_STATES,
            "settings": settings,

            "payment_gateways": available_gateways,
            "selected_gateway_key": selected_gateway_key,
            "has_active_coupons": has_any_active_coupons(),
            "is_buy_now": is_buy_now,
            "checkout_verified_phone": (
                request.session.get("checkout_verified_phone", "")
                or (profile.phone if profile and profile.phone_verified and profile.phone else "")
            ),
            **_checkout_contact_prefill(request, session),
        },
    )


@require_POST
def checkout_whatsapp_otp_send_view(request: HttpRequest) -> HttpResponse:
    """Send a WhatsApp OTP to verify the checkout contact number."""
    from accounts.exceptions import OTPRateLimitError
    from accounts.models import OTPPurpose
    from accounts.services import request_otp
    from whatsapp.exceptions import InvalidPhoneNumber
    from whatsapp.services import normalize_phone

    raw_phone = request.POST.get("phone", "").strip()
    if not raw_phone:
        return JsonResponse({"success": False, "message": "Phone number is required."}, status=400)

    try:
        phone = normalize_phone(raw_phone)
    except InvalidPhoneNumber:
        return JsonResponse(
            {"success": False, "message": "Enter a valid phone number."}, status=400
        )

    try:
        request_otp(phone=phone, purpose=OTPPurpose.CHECKOUT_PHONE, channel="whatsapp")
    except OTPRateLimitError as exc:
        return JsonResponse({"success": False, "message": str(exc)}, status=429)
    except Exception:
        logger.exception("Failed to send checkout WhatsApp OTP to %s", phone)
        return JsonResponse(
            {"success": False, "message": "Could not send the code. Please try again."},
            status=502,
        )

    request.session["checkout_otp_phone"] = phone
    request.session.pop("checkout_verified_phone", None)
    return JsonResponse({"success": True, "message": "Verification code sent on WhatsApp."})


@require_POST
def checkout_whatsapp_otp_verify_view(request: HttpRequest) -> HttpResponse:
    """Verify the WhatsApp OTP and mark the phone verified for this checkout session."""
    from accounts.exceptions import OTPVerificationError
    from accounts.models import OTPPurpose
    from accounts.services import verify_otp
    from whatsapp.exceptions import InvalidPhoneNumber
    from whatsapp.services import normalize_phone

    raw_phone = request.POST.get("phone", "").strip()
    otp_code = request.POST.get("otp_code", "").strip()
    if not raw_phone or not otp_code:
        return JsonResponse(
            {"success": False, "message": "Phone and code are required."}, status=400
        )

    try:
        phone = normalize_phone(raw_phone)
    except InvalidPhoneNumber:
        return JsonResponse(
            {"success": False, "message": "Enter a valid phone number."}, status=400
        )

    try:
        verify_otp(phone=phone, otp_code=otp_code, purpose=OTPPurpose.CHECKOUT_PHONE)
    except OTPVerificationError as exc:
        return JsonResponse({"success": False, "message": str(exc)}, status=400)

    if not request.user.is_authenticated:
        from django.contrib.auth import login
        from accounts.services import login_or_create_customer_by_phone

        if not request.session.get("guest_cart_id") and request.session.session_key:
            from cart.models import Cart

            guest_cart = Cart.objects.filter(session_key=request.session.session_key).first()
            if guest_cart:
                request.session["guest_cart_id"] = guest_cart.pk

        profile = login_or_create_customer_by_phone(phone=phone)
        login(request, profile.user, backend="django.contrib.auth.backends.ModelBackend")

    request.session["checkout_verified_phone"] = phone
    return JsonResponse({"success": True, "message": "Number verified."})


@require_http_methods(["POST"])
def checkout_place_order_view(request: HttpRequest) -> HttpResponse:
    """Place order and process payment in one HTMX step."""
    form = CheckoutPaymentForm(request.POST)
    if not form.is_valid():
        return render(
            request,
            "checkout/partials/errors.html",
            {"errors": form.errors},
            status=200,
        )

    cart = _get_checkout_cart(request=request, create=False)
    if cart is None:
        raise Http404("Cart not found.")

    if request.user.is_authenticated:
        from accounts.services import ensure_customer_profile_for_user
        profile = ensure_customer_profile_for_user(user=request.user)
    else:
        profile = None

    session = create_checkout_session(cart=cart, customer_profile=profile, session_key=request.session.session_key or "")
    
    address = None
    address_form = CheckoutAddressForm(request.POST)
    if address_form.is_valid() and address_form.cleaned_data.get("address_id") and profile:
        address = get_address_by_id(
            address_id=address_form.cleaned_data["address_id"],
            customer_profile=profile,
        )
        if address:
            update_checkout_session(checkout_session=session, address=address)
            from accounts.services import set_default_address
            set_default_address(customer_profile=profile, address_id=address.pk)

    guest_name = request.POST.get("guest_name", "").strip()
    guest_email = request.POST.get("guest_email", "").strip()
    from accounts.services import is_placeholder_email
    if is_placeholder_email(guest_email):
        # never treat the synthetic phone only placeholder as a real email
        guest_email = ""
    guest_phone = request.POST.get("guest_phone", "").strip()

    errors = {}
    if not guest_name:
        errors["guest_name"] = ["Name is required."]

    if guest_email:
        if not re.match(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$", guest_email) or "@." in guest_email:
            errors["guest_email"] = ["Enter a valid email address."]
        else:
            try:
                validate_email(guest_email)
            except ValidationError:
                errors["guest_email"] = ["Enter a valid email address."]

    if not guest_phone:
        errors["guest_phone"] = ["Phone is required."]
    else:
        if not re.match(r'^\+?\d+$', guest_phone):
            errors["guest_phone"] = ["Phone number can only contain numbers."]
        elif not re.match(r'^\+?\d{10,15}$', guest_phone):
            errors["guest_phone"] = ["Enter a valid phone number."]

    if guest_phone and "guest_phone" not in errors:
        from whatsapp.exceptions import InvalidPhoneNumber
        from whatsapp.services import normalize_phone

        verified_phone = request.session.get("checkout_verified_phone")
        if not verified_phone and profile and profile.phone_verified and profile.phone:
            verified_phone = profile.phone
        try:
            normalized_guest_phone = normalize_phone(guest_phone)
        except InvalidPhoneNumber:
            normalized_guest_phone = None
        if not verified_phone or normalized_guest_phone != verified_phone:
            errors["guest_phone"] = ["Please verify your WhatsApp number before placing the order."]

    if not address:
        guest_address_line1 = request.POST.get("guest_address_line1", "").strip()
        guest_address_line2 = request.POST.get("guest_address_line2", "").strip()
        guest_city = request.POST.get("guest_city", "").strip()
        guest_state = request.POST.get("guest_state", "").strip()
        guest_pincode = request.POST.get("guest_pincode", "").strip()

        if not guest_address_line1:
            errors["guest_address_line1"] = ["Address Line 1 is required."]
        elif re.fullmatch(r"^\d+$", guest_address_line1):
            errors["guest_address_line1"] = ["Address cannot consist of numbers only."]
        elif re.fullmatch(r"^[^a-zA-Z0-9]+$", guest_address_line1):
            errors["guest_address_line1"] = ["Address cannot consist of special characters only."]
        elif not re.search(r"[a-zA-Z]", guest_address_line1):
            errors["guest_address_line1"] = ["Enter a valid address containing letters."]

        if not guest_city:
            errors["guest_city"] = ["City is required."]
        elif re.fullmatch(r"^\d+$", guest_city):
            errors["guest_city"] = ["City cannot consist of numbers only."]
        elif re.fullmatch(r"^[^a-zA-Z0-9]+$", guest_city):
            errors["guest_city"] = ["City cannot consist of special characters only."]
        elif not re.search(r"[a-zA-Z]", guest_city):
            errors["guest_city"] = ["Enter a valid city containing letters."]

        if not guest_state:
            errors["guest_state"] = ["Emirate is required."]
        else:
            from core.models import State

            active_qs = State.objects.filter(is_active=True)
            canonical_emirate = (
                active_qs.filter(name__iexact=guest_state)
                .values_list("name", flat=True)
                .first()
            )
            if canonical_emirate:
                guest_state = canonical_emirate
            elif active_qs.exists():
                errors["guest_state"] = ["Please select a valid Emirate."]

        if not guest_pincode:
            errors["guest_pincode"] = ["PIN / Postal Code is required."]
        elif re.fullmatch(r"^[a-zA-Z\s]+$", guest_pincode):
            errors["guest_pincode"] = ["Postal code cannot contain alphabets only."]
        elif re.fullmatch(r"^[^a-zA-Z0-9]+$", guest_pincode):
            errors["guest_pincode"] = ["Postal code cannot contain special characters only."]
        elif not guest_pincode.isdigit():
            errors["guest_pincode"] = ["Postal code can only contain numbers."]
        elif len(guest_pincode) < 3:
            errors["guest_pincode"] = ["Enter a valid postal code."]

    if errors:
        return render(
            request,
            "checkout/partials/errors.html",
            {"errors": errors},
            status=200,
        )

    if not profile and not request.user.is_authenticated:
        if guest_email:
            from accounts.services import login_or_create_customer_by_email
            profile = login_or_create_customer_by_email(email=guest_email, name=guest_name)
        else:
            from accounts.services import login_or_create_customer_by_phone
            profile = login_or_create_customer_by_phone(phone=normalized_guest_phone)

    if profile:
        if normalized_guest_phone:
            update_fields = []
            if not profile.phone:
                profile.phone = normalized_guest_phone
                update_fields.append("phone")
            if not profile.phone_verified:
                profile.phone_verified = True
                update_fields.append("phone_verified")
            if not profile.notify_via_whatsapp:
                profile.notify_via_whatsapp = True
                update_fields.append("notify_via_whatsapp")
            if update_fields:
                update_fields.append("updated_at")
                profile.save(update_fields=update_fields)
        if guest_name:
            parts = guest_name.split(" ", 1)
            first_name = parts[0]
            last_name = parts[1] if len(parts) > 1 else ""
            if profile.user.first_name != first_name or profile.user.last_name != last_name:
                profile.user.first_name = first_name
                profile.user.last_name = last_name
                profile.user.save(update_fields=["first_name", "last_name"])

    if not address:
        from accounts.models import Address
        address = Address.objects.filter(
            customer_profile=profile,
            line1=guest_address_line1,
            line2=guest_address_line2,
            city=guest_city,
            pincode=guest_pincode,
        ).first()
        if not address and profile:
            address = Address.objects.create(
                customer_profile=profile,
                line1=guest_address_line1,
                line2=guest_address_line2,
                city=guest_city,
                state=guest_state,
                pincode=guest_pincode,
                label="Delivery Address"
            )
        elif address and profile:
            if getattr(address, "state", "") != guest_state or getattr(address, "pincode", "") != guest_pincode:
                address.state = guest_state
                address.pincode = guest_pincode
                address.save(update_fields=["state", "pincode", "updated_at"])
            
        if profile and address:
            from accounts.services import set_default_address
            set_default_address(customer_profile=profile, address_id=address.pk)
            
        if address:
            update_checkout_session(checkout_session=session, address=address)
            
        if session.customer_profile != profile:
            session.customer_profile = profile
            session.save(update_fields=["customer_profile", "updated_at"])

    delivery_form = CheckoutDeliveryForm(request.POST)
    if delivery_form.is_valid():
        update_checkout_session(
            checkout_session=session,
            delivery_date=delivery_form.cleaned_data.get("delivery_date"),
        )
        
    gateway_key = form.cleaned_data["gateway_key"]
    if gateway_key == "cod":
        from core.services import get_site_settings
        settings = get_site_settings()
        if cart.delivery_charge != settings.cod_delivery_charge:
            cart.delivery_charge = settings.cod_delivery_charge
            cart.save(update_fields=["delivery_charge", "updated_at"])
    else:
        from decimal import Decimal
        if cart.delivery_charge != Decimal("0.00"):
            cart.delivery_charge = Decimal("0.00")
            cart.save(update_fields=["delivery_charge", "updated_at"])

    from cart.selectors import get_cart_summary
    summary = get_cart_summary(cart=cart)
    if summary.has_stock_issues:
        from django.utils.translation import gettext as _
        is_buy_now = request.session.get("checkout_mode") == "buy_now"
        msg = _("This item just went out of stock or quantity exceeds available stock. Please review your order summary.") if is_buy_now else _("Some items in your cart are out of stock. Please review your order summary to adjust them.")
        response = render(
            request,
            "checkout/partials/errors.html",
            {"errors": {"__all__": [msg]}},
            status=200,
        )
        response["HX-Trigger"] = "stockChanged"
        return response

    if gateway_key == "stripe" and summary.grand_total < STRIPE_MIN_CHARGE:
        from django.utils.translation import gettext as _
        return render(
            request,
            "checkout/partials/errors.html",
            {
                "errors": {
                    "__all__": [
                        _("Online payment needs an order total of at least %(amount)s. Please choose Cash on Delivery.")
                        % {"amount": f"AED {STRIPE_MIN_CHARGE}"}
                    ]
                }
            },
            status=200,
        )

    try:
        from catalog.exceptions import InsufficientStockError
        order = place_order(
            checkout_session_id=session.pk,
            idempotency_key=form.cleaned_data["idempotency_key"],
            gateway_key=gateway_key,
            customer_profile=profile,
            is_guest_checkout=not request.user.is_authenticated,
        )
    except InsufficientStockError as exc:
        response = render(
            request,
            "checkout/partials/errors.html",
            {"errors": {"__all__": [str(exc)]}},
            status=200,
        )
        response["HX-Trigger"] = "stockChanged"
        return response
    except CheckoutSessionError as exc:
        return render(
            request,
            "checkout/partials/errors.html",
            {"errors": {"__all__": [str(exc)]}},
            status=200,
        )

    if normalized_guest_phone and (order.delivery_address_snapshot or {}).get("phone") != normalized_guest_phone:
        order.delivery_address_snapshot = {**(order.delivery_address_snapshot or {}), "phone": normalized_guest_phone}
        order.save(update_fields=["delivery_address_snapshot", "updated_at"])

    if meta_pixel.is_enabled():
        #stored on the order so a webhook-confirmed payment (no browser in the request) can
        #still send fbp/fbc/IP/UA to the Conversions API, and so Purchase carries checkout_type
        tracking = meta_pixel.capture_tracking_context(
            request,
            checkout_type="buy_now" if request.session.get("checkout_mode") == "buy_now" else "cart",
        )
        tracking["source_url"] = request.build_absolute_uri(
            reverse("checkout:confirmation", kwargs={"order_id": order.pk})
        )
        order.invoice_details = {**(order.invoice_details or {}), "meta_tracking": tracking}
        order.save(update_fields=["invoice_details", "updated_at"])

    payment_data = {}
    if gateway_key == "stripe":
        payment_data = {
            "success_url": request.build_absolute_uri(reverse("checkout:stripe-return"))
            + "?session_id={CHECKOUT_SESSION_ID}",
            "cancel_url": request.build_absolute_uri(reverse("checkout:checkout")) + "?payment_cancelled=1",
            "customer_email": _order_contact_email(order),
        }

    try:
        process_payment(
            order=order,
            gateway_key=gateway_key,
            payment_data=payment_data,
        )
    except Exception:
        #order already exists (place_order committed above) at CHECKOUT_PENDING —
        #a gateway outage/bad credentials here must not 500 a customer who just
        #placed a real order. The same idempotency_key on retry reuses this
        #same order rather than creating a duplicate (see place_order).
        logger.exception("Payment gateway failed to initialize: order_id=%s gateway_key=%s", order.pk, gateway_key)
        from django.utils.translation import gettext as _
        return render(
            request,
            "checkout/partials/errors.html",
            {
                "errors": {
                    "__all__": [
                        _("Online payment is temporarily unavailable. Please try again, or choose Cash on Delivery.")
                    ]
                }
            },
            status=200,
        )

    if gateway_key == "stripe":
        pay_url = reverse("checkout:stripe-pay", kwargs={"order_id": order.pk})
        if request.headers.get("HX-Request"):
            response = HttpResponse()
            response["HX-Redirect"] = pay_url
            return response
        return redirect(pay_url)

    confirmation_url = reverse("checkout:confirmation", kwargs={"order_id": order.pk})
    if request.headers.get("HX-Request"):
        response = HttpResponse()
        response["HX-Redirect"] = confirmation_url
        return response
    return redirect(confirmation_url)


@require_GET
def checkout_confirmation_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """Separate order confirmation / success page."""
    request.session["checkout_mode"] = "cart"
    from orders.models import Order
    from django.shortcuts import get_object_or_404
    order = get_object_or_404(
        Order.objects.select_related("customer_profile__user", "cart"), pk=order_id
    )
    _assert_order_access(request, order)
    #Purchase only for a real sale (order.success_at) — never for a pending / failed payment
    purchase_event = meta_pixel.purchase_page_event(order)
    return render(
        request,
        "checkout/confirmation_page.html",
        {
            "order": order,
            "mpx_events": [purchase_event] if purchase_event else [],
        },
    )


from django.views.decorators.cache import never_cache

@never_cache
@require_GET
def stripe_pay_view(request: HttpRequest, order_id: int) -> HttpResponse:
    """Redirect the browser to the Stripe-hosted Checkout Session for this order."""
    import stripe
    from orders.models import Order, OrderStatus
    from payments.models import PaymentTransaction
    from payments.adapters.concrete import _get_stripe_credentials
    from django.shortcuts import get_object_or_404

    order = get_object_or_404(
        Order.objects.select_related("customer_profile__user", "cart"), pk=order_id
    )
    _assert_order_access(request, order)

    if order.order_status != OrderStatus.CHECKOUT_PENDING:
        return redirect("catalog:plp")

    payment_tx = PaymentTransaction.objects.filter(order=order, gateway_key="stripe").last()
    _, secret_key = _get_stripe_credentials()
    if not payment_tx or not payment_tx.external_intent_id or not secret_key:
        return redirect("checkout:checkout")

    try:
        session = stripe.checkout.Session.retrieve(payment_tx.external_intent_id, api_key=secret_key).to_dict()
    except Exception:
        logger.exception("Failed to retrieve Stripe Checkout Session for order_id=%s", order.pk)
        return redirect("checkout:checkout")

    checkout_url = session.get("url")
    if not checkout_url:
        #session already completed/expired on Stripe's side — nothing to redirect to.
        return redirect("checkout:checkout")

    #an unpaid order now exists: the customer is past checkout but has NOT bought anything yet.
    #Queued (not rendered inline) because this response is a bare redirect to an
    #external domain — there's no page of ours left to render pixel JS into; it
    #flushes on whichever of our pages the browser next loads (return or cancel).
    pending_params = meta_pixel.order_params(order)
    pending_params["payment_method"] = "online"
    pending_params["payment_gateway"] = "stripe"
    meta_pixel.queue_event(request, "OnlinePaymentStarted", pending_params, custom=True)

    return redirect(checkout_url)


def _queue_payment_failed(request: HttpRequest, *, order, reason: str) -> None:
    """Report a server-detected failed online payment on the checkout page the customer lands on."""
    params = meta_pixel.order_params(order)
    params["payment_method"] = "online"
    params["failure_reason"] = reason
    meta_pixel.queue_event(request, "PaymentFailed", params, custom=True)


@never_cache
@require_GET
def stripe_return_view(request: HttpRequest) -> HttpResponse:
    """
    Handle the browser returning from Stripe's hosted Checkout page.

    Stripe redirects here with ``?session_id={CHECKOUT_SESSION_ID}`` on
    success. The redirect itself is only a UX signal, not proof of payment
    (Stripe's own guidance) — we retrieve the Session server-side and check
    its ``payment_status`` before confirming anything. The webhook
    (payments.views.stripe_webhook_view) is the authoritative, independent
    confirmation path; both converge on the same idempotent
    confirm_payment_success/failed, so whichever arrives first wins and the
    other is a no-op.
    """
    import stripe
    from payments.models import PaymentTransaction
    from payments.adapters.concrete import _get_stripe_credentials
    from payments.services import confirm_payment_success, confirm_payment_failed

    session_id = request.GET.get("session_id", "")
    if not session_id:
        return redirect("checkout:checkout")

    payment_tx = (
        PaymentTransaction.objects.filter(external_intent_id=session_id, gateway_key="stripe")
        .select_related("order", "order__customer_profile__user", "order__cart")
        .last()
    )
    if not payment_tx or not payment_tx.order:
        return redirect("checkout:checkout")

    order = payment_tx.order
    _assert_order_access(request, order)

    _, secret_key = _get_stripe_credentials()
    if not secret_key:
        return redirect("checkout:checkout")

    try:
        session = stripe.checkout.Session.retrieve(session_id, api_key=secret_key).to_dict()
    except Exception:
        logger.exception("Failed to retrieve Stripe Checkout Session on return: session_id=%s", session_id)
        #can't verify yet — webhook may still confirm it; show processing, not failure.
        return redirect("checkout:confirmation", order_id=order.pk)

    payment_status = session.get("payment_status")
    if payment_status in ("paid", "no_payment_required"):
        payment_intent_id = str(session.get("payment_intent") or "")
        confirm_payment_success(payment_transaction=payment_tx, external_transaction_id=payment_intent_id)
        return redirect("checkout:confirmation", order_id=order.pk)

    if payment_status == "unpaid" and session.get("status") == "expired":
        confirm_payment_failed(payment_transaction=payment_tx)
        _queue_payment_failed(request, order=order, reason="session_expired")
        return redirect("checkout:checkout")

    #still unpaid but open (e.g. an async payment method awaiting confirmation) —
    #don't assert failure; let the confirmation page show a processing state
    #until the webhook (async_payment_succeeded/failed) converges it.
    return redirect("checkout:confirmation", order_id=order.pk)


@require_POST
def checkout_coupon_apply_view(request: HttpRequest) -> HttpResponse:
    """Validate and apply a coupon code from checkout."""
    from cart.forms import CartCouponForm
    from cart.services import apply_coupon
    from marketing.exceptions import InvalidCouponError
    from django.contrib import messages
    from cart.selectors import get_cart_for_request
    from django.utils.translation import gettext as _

    form = CartCouponForm(request.POST)
    if not form.is_valid():
        messages.error(request, _("Enter a valid coupon code."))
        return redirect("checkout:checkout")

    cart = _get_checkout_cart(request=request, create=False)
    if cart is None:
        raise Http404("Cart not found.")

    try:
        apply_coupon(cart=cart, code=form.cleaned_data["code"])
        messages.success(request, _("Coupon applied successfully!"))
    except InvalidCouponError as exc:
        messages.error(request, str(exc))

    return redirect("checkout:checkout")


@require_POST
def checkout_coupon_remove_view(request: HttpRequest) -> HttpResponse:
    """Remove any applied coupon from the cart from checkout."""
    from cart.services import remove_coupon
    from cart.selectors import get_cart_for_request
    from django.contrib import messages
    from django.utils.translation import gettext as _
    
    cart = _get_checkout_cart(request=request, create=False)
    if cart:
        remove_coupon(cart=cart)
        messages.success(request, _("Coupon removed."))
    return redirect("checkout:checkout")
