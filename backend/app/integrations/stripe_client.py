"""Minimal Stripe REST client (no SDK) with idempotency keys and webhook verification.

Every write sends an ``Idempotency-Key`` header, so retrying a failed publish or
checkout never creates duplicate Stripe objects. Webhook signatures are
verified with HMAC-SHA256 over ``"{timestamp}.{raw_body}"`` exactly as Stripe
documents, with a replay-tolerance window.
"""

import hashlib
import hmac
import json
import time
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import urlencode

import httpx

from app.config import Settings

# Currencies Stripe charges in whole units (no minor unit).
ZERO_DECIMAL_CURRENCIES = frozenset(
    "BIF CLP DJF GNF JPY KMF KRW MGA PYG RWF UGX VND VUV XAF XOF XPF".split()
)
STRIPE_API_VERSION = "2024-06-20"


class StripeError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        super().__init__(message)


class WebhookSignatureError(ValueError):
    pass


def to_minor_units(amount: Decimal, currency: str) -> int:
    if currency.upper() in ZERO_DECIMAL_CURRENCIES:
        return int(amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def from_minor_units(value: int, currency: str) -> Decimal:
    if currency.upper() in ZERO_DECIMAL_CURRENCIES:
        return Decimal(value).quantize(Decimal("0.01"))
    return (Decimal(value) / 100).quantize(Decimal("0.01"))


def _flatten(data: dict[str, Any], prefix: str = "") -> list[tuple[str, str]]:
    """Encode nested params the way Stripe expects (a[b][0][c]=...)."""
    out: list[tuple[str, str]] = []
    for key, value in data.items():
        name = f"{prefix}[{key}]" if prefix else key
        if value is None:
            continue
        if isinstance(value, dict):
            out.extend(_flatten(value, name))
        elif isinstance(value, (list, tuple)):
            for i, item in enumerate(value):
                if isinstance(item, dict):
                    out.extend(_flatten(item, f"{name}[{i}]"))
                else:
                    out.append((f"{name}[{i}]", str(item)))
        elif isinstance(value, bool):
            out.append((name, "true" if value else "false"))
        else:
            out.append((name, str(value)))
    return out


class StripeClient:
    def __init__(
        self,
        *,
        secret_key: str,
        api_base: str = "https://api.stripe.com",
        transport: httpx.BaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._key = secret_key
        self._base = api_base.rstrip("/")
        self._transport = transport
        self._timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self._key}",
            "Stripe-Version": STRIPE_API_VERSION,
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        encoded = _flatten(params or {})
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as c:
                if method == "GET":
                    r = c.get(f"{self._base}{path}", params=encoded, headers=headers)
                else:
                    r = c.request(
                        method,
                        f"{self._base}{path}",
                        content=urlencode(encoded).encode(),
                        headers={**headers, "Content-Type": "application/x-www-form-urlencoded"},
                    )
        except httpx.HTTPError as exc:
            raise StripeError(0, f"Could not reach Stripe: {exc.__class__.__name__}") from None
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code >= 400:
            message = (body.get("error") or {}).get("message") or f"Stripe error {r.status_code}"
            raise StripeError(r.status_code, message)
        return body

    # --- Catalog -------------------------------------------------------------
    def create_product(self, *, name: str, description: str, metadata: dict, images: list[str],
                       idempotency_key: str) -> dict[str, Any]:
        params: dict[str, Any] = {"name": name[:250], "metadata": metadata}
        if description:
            params["description"] = description[:5000]
        if images:
            params["images"] = images[:8]
        return self._request("POST", "/v1/products", params=params, idempotency_key=idempotency_key)

    def create_price(self, *, product_id: str, unit_amount: int, currency: str, metadata: dict,
                     idempotency_key: str) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/prices",
            params={"product": product_id, "unit_amount": unit_amount,
                    "currency": currency.lower(), "metadata": metadata},
            idempotency_key=idempotency_key,
        )

    def archive_product(self, product_id: str, *, idempotency_key: str) -> dict[str, Any]:
        return self._request("POST", f"/v1/products/{product_id}", params={"active": False},
                             idempotency_key=idempotency_key)

    def archive_price(self, price_id: str, *, idempotency_key: str) -> dict[str, Any]:
        return self._request("POST", f"/v1/prices/{price_id}", params={"active": False},
                             idempotency_key=idempotency_key)

    # --- Checkout ------------------------------------------------------------
    def create_checkout_session(self, *, price_id: str, success_url: str, cancel_url: str,
                                metadata: dict, idempotency_key: str) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/checkout/sessions",
            params={
                "mode": "payment",
                "line_items": [{"price": price_id, "quantity": 1}],
                "success_url": success_url,
                "cancel_url": cancel_url,
                "metadata": metadata,
                "payment_intent_data": {"metadata": metadata},
            },
            idempotency_key=idempotency_key,
        )

    # --- Reads ---------------------------------------------------------------
    def retrieve_payment_intent(self, pi_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/payment_intents/{pi_id}",
                             params={"expand": ["latest_charge.balance_transaction"]})

    def retrieve_balance_transaction(self, bt_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/balance_transactions/{bt_id}")

    def retrieve_balance(self) -> dict[str, Any]:
        return self._request("GET", "/v1/balance")


def verify_webhook(payload: bytes, signature_header: str | None, secret: str,
                   *, tolerance_seconds: int = 300, now: float | None = None) -> dict[str, Any]:
    """Verify a Stripe-Signature header and return the parsed event."""
    if not signature_header:
        raise WebhookSignatureError("Missing Stripe-Signature header.")
    timestamp: str | None = None
    signatures: list[str] = []
    for part in signature_header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            timestamp = value
        elif key == "v1":
            signatures.append(value)
    if timestamp is None or not timestamp.isdigit() or not signatures:
        raise WebhookSignatureError("Malformed Stripe-Signature header.")
    signed = f"{timestamp}.".encode() + payload
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, s) for s in signatures):
        raise WebhookSignatureError("Signature does not match.")
    current = time.time() if now is None else now
    if abs(current - int(timestamp)) > tolerance_seconds:
        raise WebhookSignatureError("Signature timestamp is outside the tolerance window.")
    try:
        event = json.loads(payload)
    except ValueError:
        raise WebhookSignatureError("Body is not valid JSON.") from None
    if not isinstance(event, dict) or "id" not in event or "type" not in event:
        raise WebhookSignatureError("Body is not a Stripe event.")
    return event


def sign_webhook_payload(payload: bytes, secret: str, timestamp: int | None = None) -> str:
    """Build a valid Stripe-Signature header (tests and local simulation)."""
    ts = int(time.time()) if timestamp is None else timestamp
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


_transport_override: httpx.BaseTransport | None = None


def set_stripe_transport(transport: httpx.BaseTransport | None) -> None:
    """Tests only: route Stripe calls to a fake transport."""
    global _transport_override
    _transport_override = transport


def get_stripe(settings: Settings) -> StripeClient:
    if settings.stripe_secret_key is None:
        raise StripeError(0, "Stripe is not configured (STRIPE_SECRET_KEY).")
    return StripeClient(
        secret_key=settings.stripe_secret_key.get_secret_value(),
        api_base=settings.stripe_api_base,
        transport=_transport_override,
    )
