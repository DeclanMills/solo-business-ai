"""Milestone 10: storefront publishing, Stripe Checkout, webhooks, actual-money
booking, signed delivery and refunds. All external calls use fake transports.
"""

import json
import re
import time
from decimal import Decimal
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select

from app.auth.owner import Owner
from app.db.models import (
    Approval,
    AuditLog,
    DownloadGrant,
    ExternalAction,
    FinancialEntry,
    Order,
    StorefrontListing,
)
from app.db.scope import business_scope
from app.deliverables.service import generate_and_store_deliverables
from app.integrations.email import ConsoleEmailSender, ResendEmailSender, set_email_override
from app.integrations.storage import LocalStorage, StorageError, SupabaseStorage
from app.integrations.stripe_client import (
    WebhookSignatureError,
    from_minor_units,
    set_stripe_transport,
    sign_webhook_payload,
    to_minor_units,
    verify_webhook,
)
from app.services import approvals as approval_service
from app.services import emergency_stop
from app.storefront.listings import propose_listing_from_marketing_review
from tests.conftest import OWNER_ID

WEBHOOK_SECRET = "whsec_test_secret_value"


class FakeStripe:
    """In-memory Stripe: honours Idempotency-Key replay like the real API."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict, str | None]] = []
        self.replays: dict[str, dict] = {}
        self.fail_next: int = 0
        self.counter = 0
        self.objects: dict[str, dict] = {}
        self.fee_minor = 59

    def _id(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}_{self.counter:04d}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        form = dict(httpx.QueryParams(request.content.decode())) if method == "POST" else {}
        key = request.headers.get("Idempotency-Key")
        self.calls.append((method, path, form, key))
        assert request.headers["Authorization"].startswith("Bearer sk_test_")
        if self.fail_next:
            self.fail_next -= 1
            return httpx.Response(500, json={"error": {"message": "Stripe is having a moment"}})
        if method == "POST":
            assert key, f"write without idempotency key: {path}"
            if key in self.replays:
                return httpx.Response(200, json=self.replays[key])
        md = {k[9:-1]: v for k, v in form.items() if k.startswith("metadata[")}
        if path == "/v1/products" and method == "POST":
            body = {"id": self._id("prod"), "object": "product", "metadata": md, "livemode": False}
        elif path == "/v1/prices" and method == "POST":
            body = {"id": self._id("price"), "object": "price", "product": form["product"],
                    "unit_amount": int(form["unit_amount"]), "currency": form["currency"],
                    "metadata": md, "livemode": False}
            self.objects[body["id"]] = body
        elif path.startswith("/v1/prices/") or path.startswith("/v1/products/"):
            body = {"id": path.rsplit("/", 1)[1], "active": False}
        elif path == "/v1/checkout/sessions":
            sid = self._id("cs_test")
            body = {"id": sid, "url": f"https://checkout.stripe.test/{sid}", "metadata": md}
        elif path.startswith("/v1/payment_intents/"):
            pi = path.rsplit("/", 1)[1]
            body = {"id": pi, "metadata": self.objects.get(pi, {}),
                    "latest_charge": {"id": f"ch_for_{pi}", "balance_transaction": {
                        "id": f"txn_{pi}", "fee": self.fee_minor, "currency": "gbp"}}}
        elif path.startswith("/v1/balance_transactions/"):
            body = {"id": path.rsplit("/", 1)[1], "fee": self.fee_minor, "currency": "gbp"}
        elif path == "/v1/balance":
            body = {"object": "balance", "livemode": False}
        else:
            return httpx.Response(404, json={"error": {"message": "unknown"}})
        if key:
            self.replays[key] = body
        return httpx.Response(200, json=body)


@pytest.fixture
def settings(make_settings, tmp_path):
    return make_settings(
        agent_provider="mock",
        external_actions_enabled=True,
        stripe_secret_key="sk_test_fake",
        stripe_webhook_secret=WEBHOOK_SECRET,
        public_base_url="http://testserver",
        deliverables_storage_dir=str(tmp_path / "files"),
        email_provider="console",
        storage_backend="local",
    )


@pytest.fixture
def stripe():
    fake = FakeStripe()
    set_stripe_transport(httpx.MockTransport(fake.handler))
    yield fake
    set_stripe_transport(None)


@pytest.fixture
def outbox():
    sender = ConsoleEmailSender()
    set_email_override(sender)
    yield sender.outbox
    set_email_override(None)


def _business(client, headers, slug="shop") -> str:
    res = client.post("/api/v1/businesses", headers=headers,
                      json={"name": f"Biz {slug}", "slug": slug, "status": "active", "currency": "GBP"})
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _clear_stop(client, headers):
    res = client.post("/api/v1/system/emergency-stop/clear", headers=headers,
                      json={"reason": "Ready to test the storefront"})
    assert res.status_code == 200, res.text


def _deliverables(client, headers, biz) -> list[dict]:
    res = client.post(f"/api/v1/businesses/{biz}/deliverables/generate", headers=headers,
                      json={"generator_key": "excel_job_manager", "title": "Job Manager",
                            "context": {"title": "Job Manager", "currency": "GBP"}})
    assert res.status_code in (200, 201), res.text
    return res.json()


def _publish(client, headers, biz, files, price="24.00") -> dict:
    res = client.post(f"/api/v1/businesses/{biz}/storefront/listings/propose", headers=headers,
                      json={"title": "Job Manager Pro", "headline": "Run every job from one sheet",
                            "description": "Quotes, jobs and invoices.", "bullet_points": ["Quotes", "Invoices"],
                            "price": price, "currency": "GBP",
                            "deliverable_ids": [f["id"] for f in files]})
    assert res.status_code == 201, res.text
    approval_id = res.json()["approval_id"]
    res = client.post(f"/api/v1/approvals/{approval_id}/approve", headers=headers, json={"reason": "ok"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["execution_status"] == "executed", body
    listings = client.get(f"/api/v1/businesses/{biz}/storefront/listings", headers=headers).json()
    return listings[0]


def _event(event_id, etype, obj, created=None) -> dict:
    return {"id": event_id, "type": etype, "livemode": False,
            "created": created or int(time.time()), "data": {"object": obj}}


def _post_webhook(client, event, secret=WEBHOOK_SECRET):
    payload = json.dumps(event).encode()
    return client.post("/webhooks/stripe", content=payload,
                       headers={"Stripe-Signature": sign_webhook_payload(payload, secret),
                                "Content-Type": "application/json"})


def _session_obj(listing, biz, sid="cs_paid_1", pi="pi_1", email="buyer@example.com", amount=2400):
    return {"id": sid, "object": "checkout.session", "payment_status": "paid", "amount_total": amount,
            "currency": "gbp", "payment_intent": pi, "customer_details": {"email": email},
            "metadata": {"business_id": biz, "listing_id": listing["id"]}}


def _entries(db_session, biz):
    with business_scope(db_session, UUID(biz)) as scoped:
        return db_session.execute(scoped.select(FinancialEntry)).scalars().all()


# --- Unit: Stripe helpers ----------------------------------------------------------

def test_minor_units_and_zero_decimal_currencies():
    assert to_minor_units(Decimal("24.00"), "GBP") == 2400
    assert to_minor_units(Decimal("0.015"), "usd") == 2
    assert to_minor_units(Decimal("500"), "JPY") == 500
    assert from_minor_units(2499, "GBP") == Decimal("24.99")
    assert from_minor_units(500, "JPY") == Decimal("500.00")


def test_webhook_signature_verification():
    payload = json.dumps({"id": "evt_1", "type": "x"}).encode()
    header = sign_webhook_payload(payload, WEBHOOK_SECRET)
    assert verify_webhook(payload, header, WEBHOOK_SECRET)["id"] == "evt_1"
    with pytest.raises(WebhookSignatureError):
        verify_webhook(payload, header, "whsec_other")
    with pytest.raises(WebhookSignatureError):
        verify_webhook(payload + b" ", header, WEBHOOK_SECRET)
    old = sign_webhook_payload(payload, WEBHOOK_SECRET, timestamp=int(time.time()) - 3600)
    with pytest.raises(WebhookSignatureError):
        verify_webhook(payload, old, WEBHOOK_SECRET, tolerance_seconds=300)
    with pytest.raises(WebhookSignatureError):
        verify_webhook(payload, None, WEBHOOK_SECRET)


def test_local_storage_rejects_path_traversal(tmp_path):
    store = LocalStorage(str(tmp_path))
    store.put("biz/a.txt", b"hi", "text/plain")
    assert store.get("biz/a.txt") == b"hi"
    for bad in ("../x", "/etc/passwd", "biz/../../x", "a\\b", ""):
        with pytest.raises(StorageError):
            store.put(bad, b"x", "text/plain")


def test_supabase_storage_upload_and_signed_url():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("x-upsert")))
        assert request.headers["Authorization"] == "Bearer service-key"
        if request.url.path.endswith("/object/sign/deliverables/biz/f.xlsx"):
            return httpx.Response(200, json={"signedURL": "/object/sign/deliverables/biz/f.xlsx?token=abc"})
        return httpx.Response(200, json={})

    store = SupabaseStorage(url="https://proj.supabase.co", service_role_key="service-key",
                            bucket="deliverables", transport=httpx.MockTransport(handler))
    store.put("biz/f.xlsx", b"data", "application/octet-stream")
    url = store.signed_url("biz/f.xlsx", expires_in=60, download_name="f.xlsx")
    assert url == "https://proj.supabase.co/storage/v1/object/sign/deliverables/biz/f.xlsx?token=abc&download=f.xlsx"
    assert seen[0] == ("POST", "/storage/v1/object/deliverables/biz/f.xlsx", "true")


def test_resend_sender_uses_idempotency_key():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["key"] = request.headers.get("Idempotency-Key")
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": "email_123"})

    from app.integrations.email import EmailMessage

    sender = ResendEmailSender(api_key="re_x", sender="Shop <shop@example.com>", reply_to=None,
                               transport=httpx.MockTransport(handler))
    result = sender.send(EmailMessage(to="b@example.com", subject="s", html="<p>h</p>", text="t"),
                         idempotency_key="delivery-1")
    assert result.message_id == "email_123"
    assert captured["key"] == "delivery-1"
    assert captured["body"]["to"] == ["b@example.com"]


def test_config_refuses_external_actions_without_payment_setup(make_settings):
    with pytest.raises(Exception, match="STRIPE_SECRET_KEY"):
        make_settings(external_actions_enabled=True)
    with pytest.raises(Exception, match="Live Stripe keys"):
        make_settings(stripe_secret_key="sk_live_abc")


# --- End to end ------------------------------------------------------------------

def test_publish_requires_approval_and_uses_idempotency_keys(client, owner_headers, stripe, db_session):
    biz = _business(client, owner_headers)
    _clear_stop(client, owner_headers)
    files = _deliverables(client, owner_headers, biz)
    res = client.post(f"/api/v1/businesses/{biz}/storefront/listings/propose", headers=owner_headers,
                      json={"title": "Job Manager Pro", "price": "24.00", "currency": "GBP",
                            "deliverable_ids": [files[0]["id"]]})
    assert res.status_code == 201
    # Nothing is published and Stripe is untouched until the owner approves.
    assert stripe.calls == []
    assert client.get(f"/api/v1/businesses/{biz}/storefront/listings", headers=owner_headers).json() == []

    approval_id = res.json()["approval_id"]
    res = client.post(f"/api/v1/approvals/{approval_id}/approve", headers=owner_headers, json={"reason": "ok"})
    assert res.json()["execution_status"] == "executed"
    writes = [c for c in stripe.calls if c[0] == "POST"]
    assert [c[3] for c in writes] == [f"publish-{approval_id}-product", f"publish-{approval_id}-price"]
    price_call = writes[1][2]
    assert price_call["unit_amount"] == "2400" and price_call["currency"] == "gbp"

    listing = client.get(f"/api/v1/businesses/{biz}/storefront/listings", headers=owner_headers).json()[0]
    assert listing["status"] == "live" and listing["url"].endswith(f"/store/{listing['slug']}")
    page = client.get(f"/store/{listing['slug']}")
    assert page.status_code == 200 and "Job Manager Pro" in page.text and "Buy now" in page.text

    # Re-executing is a no-op.
    res = client.post(f"/api/v1/approvals/{approval_id}/execute", headers=owner_headers)
    assert res.status_code == 200 and res.json()["already_executed"] is True
    assert len([c for c in stripe.calls if c[0] == "POST"]) == 2
    with business_scope(db_session, UUID(biz)) as scoped:
        actions = db_session.execute(scoped.select(ExternalAction)).scalars().all()
    assert {a.operation for a in actions} == {"create_product", "create_price"}


def test_failed_publish_is_marked_failed_and_retry_is_safe(client, owner_headers, stripe):
    biz = _business(client, owner_headers)
    _clear_stop(client, owner_headers)
    files = _deliverables(client, owner_headers, biz)
    res = client.post(f"/api/v1/businesses/{biz}/storefront/listings/propose", headers=owner_headers,
                      json={"title": "Retry Me", "price": "10.00", "currency": "GBP",
                            "deliverable_ids": [files[0]["id"]]})
    approval_id = res.json()["approval_id"]
    # Product is created, then the price call fails.
    stripe.fail_next = 0
    original = stripe.handler
    state = {"n": 0}

    def flaky(request):
        if request.url.path == "/v1/prices" and state["n"] == 0:
            state["n"] += 1
            return httpx.Response(500, json={"error": {"message": "boom"}})
        return original(request)

    set_stripe_transport(httpx.MockTransport(flaky))
    res = client.post(f"/api/v1/approvals/{approval_id}/approve", headers=owner_headers, json={"reason": "ok"})
    assert res.status_code == 200
    assert res.json()["execution_status"] == "failed"
    assert "boom" in res.json()["execution_result"]["error"]
    assert client.get(f"/api/v1/businesses/{biz}/storefront/listings", headers=owner_headers).json() == []

    res = client.post(f"/api/v1/approvals/{approval_id}/execute", headers=owner_headers)
    assert res.status_code == 200, res.text
    products = [c for c in stripe.calls if c[1] == "/v1/products"]
    # Same idempotency key on retry -> Stripe returns the same product, no duplicate.
    assert len({c[3] for c in products}) == 1
    listings = client.get(f"/api/v1/businesses/{biz}/storefront/listings", headers=owner_headers).json()
    assert len(listings) == 1 and listings[0]["stripe_product_id"] == "prod_0001"


def test_publish_blocked_by_emergency_stop(client, owner_headers, stripe):
    biz = _business(client, owner_headers)
    files = _deliverables(client, owner_headers, biz)  # stop is active by default
    res = client.post(f"/api/v1/businesses/{biz}/storefront/listings/propose", headers=owner_headers,
                      json={"title": "Blocked", "price": "5.00", "currency": "GBP",
                            "deliverable_ids": [files[0]["id"]]})
    approval_id = res.json()["approval_id"]
    res = client.post(f"/api/v1/approvals/{approval_id}/approve", headers=owner_headers, json={"reason": "ok"})
    assert res.json()["execution_status"] == "blocked"
    assert stripe.calls == []


def test_checkout_webhook_books_money_and_delivers_files(client, owner_headers, stripe, outbox, db_session):
    biz = _business(client, owner_headers)
    _clear_stop(client, owner_headers)
    files = _deliverables(client, owner_headers, biz)
    listing = _publish(client, owner_headers, biz, files[:1])

    res = client.post(f"/store/{listing['slug']}/checkout", follow_redirects=False)
    assert res.status_code == 303 and res.headers["location"].startswith("https://checkout.stripe.test/")
    cs_call = [c for c in stripe.calls if c[1] == "/v1/checkout/sessions"][0]
    assert cs_call[2]["metadata[business_id]"] == biz
    assert cs_call[2]["payment_intent_data[metadata][listing_id]"] == listing["id"]
    assert cs_call[2]["line_items[0][price]"] == listing["stripe_price_id"]

    # The thank-you page alone never creates an order.
    assert client.get(f"/store/{listing['slug']}/thanks").status_code == 200
    assert client.get(f"/api/v1/businesses/{biz}/storefront/orders", headers=owner_headers).json() == []

    event = _event("evt_paid_1", "checkout.session.completed", _session_obj(listing, biz))
    res = _post_webhook(client, event)
    assert res.status_code == 200 and res.json()["outcome"] == "order_created"
    # Replays and duplicate events never double-book.
    assert _post_webhook(client, event).json()["outcome"] == "duplicate_event"
    dup = _event("evt_paid_1b", "checkout.session.async_payment_succeeded", _session_obj(listing, biz))
    assert _post_webhook(client, dup).json()["outcome"] == "order_exists"

    orders = client.get(f"/api/v1/businesses/{biz}/storefront/orders", headers=owner_headers).json()
    assert len(orders) == 1
    order = orders[0]
    assert order["amount_total"] == "24.00" and order["fee_amount"] == "0.59"
    assert order["delivery_status"] == "sent" and order["customer_email"] == "buyer@example.com"

    entries = _entries(db_session, biz)
    assert sorted((e.entry_type, e.category, e.amount, e.source) for e in entries) == [
        ("expense", "payment_processing_fees", Decimal("0.59"), "stripe"),
        ("revenue", "sales", Decimal("24.00"), "stripe"),
    ]

    # Buyer email contains a working, counted download link.
    assert len(outbox) == 1 and outbox[0].to == "buyer@example.com"
    link = re.search(r"http://testserver(/d/[A-Za-z0-9_\-]+)", outbox[0].text).group(1)
    page = client.get(link)
    assert page.status_code == 200 and files[0]["file_name"] in page.text
    dl = client.get(f"{link}/{files[0]['id']}")
    assert dl.status_code == 200 and dl.content[:2] == b"PK"
    assert "attachment" in dl.headers["content-disposition"]
    # A file from another listing cannot be fetched with this token.
    assert client.get(f"{link}/{files[1]['id']}").status_code == 404
    # Tamper with the secret; pick a suffix guaranteed to differ from the real one.
    tampered_suffix = "abc" if not link.endswith("abc") else "xyz"
    assert client.get(link[:-3] + tampered_suffix).status_code == 404


def test_download_limit_and_redelivery_revokes_old_link(client, owner_headers, stripe, outbox, settings):
    biz = _business(client, owner_headers)
    _clear_stop(client, owner_headers)
    files = _deliverables(client, owner_headers, biz)
    listing = _publish(client, owner_headers, biz, files[:1])
    _post_webhook(client, _event("evt_a", "checkout.session.completed", _session_obj(listing, biz)))
    link = re.search(r"http://testserver(/d/\S+)", outbox[0].text).group(1)
    for _ in range(settings.download_link_max_downloads):
        assert client.get(f"{link}/{files[0]['id']}").status_code == 200
    limited = client.get(f"{link}/{files[0]['id']}")
    assert limited.status_code == 410 and "limit" in limited.text

    order_id = client.get(f"/api/v1/businesses/{biz}/storefront/orders", headers=owner_headers).json()[0]["id"]
    res = client.post(f"/api/v1/businesses/{biz}/storefront/orders/{order_id}/deliver", headers=owner_headers)
    assert res.json()["status"] == "sent" and res.json()["download_url"].startswith("http://testserver/d/")
    new_link = res.json()["download_url"].replace("http://testserver", "")
    assert client.get(link).status_code == 410  # old link revoked
    assert client.get(f"{new_link}/{files[0]['id']}").status_code == 200


def test_refunds_are_booked_and_full_refund_revokes_access(client, owner_headers, stripe, outbox, db_session):
    biz = _business(client, owner_headers)
    _clear_stop(client, owner_headers)
    files = _deliverables(client, owner_headers, biz)
    listing = _publish(client, owner_headers, biz, files[:1])
    _post_webhook(client, _event("evt_b", "checkout.session.completed", _session_obj(listing, biz, pi="pi_r")))
    link = re.search(r"http://testserver(/d/\S+)", outbox[0].text).group(1)
    charge = {"id": "ch_for_pi_r", "object": "charge", "payment_intent": "pi_r", "amount_refunded": 1000,
              "metadata": {"business_id": biz, "listing_id": listing["id"]}}
    assert _post_webhook(client, _event("evt_r1", "charge.refunded", charge)).json()["outcome"] == "refund_recorded"
    order = client.get(f"/api/v1/businesses/{biz}/storefront/orders", headers=owner_headers).json()[0]
    assert order["status"] == "partially_refunded" and order["amount_refunded"] == "10.00"
    assert client.get(link).status_code == 200

    charge["amount_refunded"] = 2400
    assert _post_webhook(client, _event("evt_r2", "charge.refunded", charge)).json()["outcome"] == "refund_recorded"
    # Same cumulative amount again (new event id) books nothing more.
    assert _post_webhook(client, _event("evt_r3", "charge.refunded", charge)).json()["outcome"] == "refund_already_recorded"
    order = client.get(f"/api/v1/businesses/{biz}/storefront/orders", headers=owner_headers).json()[0]
    assert order["status"] == "refunded" and order["delivery_status"] == "revoked"
    refunds = [e.amount for e in _entries(db_session, biz) if e.category == "refunds"]
    assert sorted(refunds) == [Decimal("10.00"), Decimal("14.00")]
    assert client.get(link).status_code == 410


def test_webhook_rejects_bad_signature_and_foreign_events(client, owner_headers, stripe):
    event = _event("evt_x", "checkout.session.completed", {"id": "cs_x", "metadata": {}})
    assert _post_webhook(client, event, secret="whsec_wrong").status_code == 400
    res = client.post("/webhooks/stripe", content=b"{}")
    assert res.status_code == 400
    assert _post_webhook(client, event).json()["outcome"] == "ignored_not_ours"
    other = _event("evt_y", "customer.created", {"id": "cus_1"})
    assert _post_webhook(client, other).json()["outcome"] == "ignored_event_type"
    live = _event("evt_z", "checkout.session.completed", {"id": "cs_z", "metadata": {
        "business_id": "11111111-1111-4111-8111-111111111111", "listing_id": "11111111-1111-4111-8111-111111111111"}})
    live["livemode"] = True
    assert _post_webhook(client, live).json()["outcome"] == "ignored_livemode_mismatch"


def test_emergency_stop_blocks_checkout_but_still_records_payment(client, owner_headers, stripe, outbox, db_session):
    biz = _business(client, owner_headers)
    _clear_stop(client, owner_headers)
    files = _deliverables(client, owner_headers, biz)
    listing = _publish(client, owner_headers, biz, files[:1])
    res = client.post("/api/v1/system/emergency-stop/activate", headers=owner_headers,
                      json={"reason": "Pause everything"})
    assert res.status_code == 200, res.text
    page = client.get(f"/store/{listing['slug']}")
    assert "Buy now" not in page.text
    assert client.post(f"/store/{listing['slug']}/checkout", follow_redirects=False).status_code == 409

    # A payment completed before the stop is still recorded, but delivery waits.
    _post_webhook(client, _event("evt_s", "checkout.session.completed", _session_obj(listing, biz)))
    order = client.get(f"/api/v1/businesses/{biz}/storefront/orders", headers=owner_headers).json()[0]
    assert order["delivery_status"] == "pending" and "emergency stop" in order["delivery_error"]
    assert outbox == []
    assert any(e.category == "sales" for e in _entries(db_session, biz))
    _clear_stop(client, owner_headers)
    res = client.post(f"/api/v1/businesses/{biz}/storefront/orders/{order['id']}/deliver", headers=owner_headers)
    assert res.json()["status"] == "sent" and len(outbox) == 1


def test_unpublish_via_approval_archives_stripe_objects(client, owner_headers, stripe):
    biz = _business(client, owner_headers)
    _clear_stop(client, owner_headers)
    files = _deliverables(client, owner_headers, biz)
    listing = _publish(client, owner_headers, biz, files[:1])
    res = client.post(f"/api/v1/businesses/{biz}/storefront/listings/{listing['id']}/unpublish",
                      headers=owner_headers, json={})
    assert res.status_code == 201
    assert client.get(f"/store/{listing['slug']}").text.count("Buy now") == 1  # still live until approved
    res = client.post(f"/api/v1/approvals/{res.json()['approval_id']}/approve", headers=owner_headers,
                      json={"reason": "stop"})
    assert res.json()["execution_status"] == "executed"
    archived = [c for c in stripe.calls if c[2].get("active") == "false"]
    assert len(archived) == 2
    assert "Buy now" not in client.get(f"/store/{listing['slug']}").text
    assert client.post(f"/store/{listing['slug']}/checkout", follow_redirects=False).status_code == 409


def test_cross_business_isolation_for_storefront(client, owner_headers, stripe, outbox):
    a = _business(client, owner_headers, "shop-a")
    b = _business(client, owner_headers, "shop-b")
    _clear_stop(client, owner_headers)
    files_b = _deliverables(client, owner_headers, b)
    res = client.post(f"/api/v1/businesses/{a}/storefront/listings/propose", headers=owner_headers,
                      json={"title": "Steal", "price": "5.00", "currency": "GBP",
                            "deliverable_ids": [files_b[0]["id"]]})
    assert res.status_code == 422
    listing = _publish(client, owner_headers, b, files_b[:1])
    # Forged metadata pointing business A at B's listing is ignored.
    obj = _session_obj(listing, a, sid="cs_forged")
    assert _post_webhook(client, _event("evt_f", "checkout.session.completed", obj)).json()["outcome"] == "unknown_listing"
    assert client.get(f"/api/v1/businesses/{a}/storefront/orders", headers=owner_headers).json() == []


def test_marketing_review_approval_auto_proposes_listing(client, owner_headers, db_session, settings, stripe):
    owner = Owner(user_id=str(OWNER_ID))
    headers = owner_headers
    biz = _business(client, headers, "auto")
    prod = client.post(f"/api/v1/businesses/{biz}/products", headers=headers,
                       json={"name": "Job Manager", "unit_price": "19.00", "currency": "GBP"}).json()
    root = client.post(f"/api/v1/businesses/{biz}/tasks", headers=headers,
                       json={"title": "Build product", "task_type": "product", "product_id": prod["id"]}).json()
    assert "id" in root, root
    biz_id = UUID(biz)
    product_files = generate_and_store_deliverables(
        db_session, settings, business_id=biz_id, generator_key="excel_job_manager",
        context={"title": "Job Manager"}, originating_task_id=UUID(root["id"]), approval_status="approved")
    review, _ = approval_service.request_approval(
        db_session, business_id=biz_id, owner=owner, action_type="deliverable_review",
        summary="Review marketing", payload={}, requested_by="agent:marketing", task_id=UUID(root["id"]))
    generate_and_store_deliverables(
        db_session, settings, business_id=biz_id, generator_key="marketing_assets",
        context={"title": "Job Manager", "headline": "Every job, one sheet", "price": "24.00",
                 "currency": "GBP", "bullet_points": ["Quotes"]},
        originating_task_id=UUID(root["id"]), approval_id=review.id)
    approval_service.approve_approval(db_session, owner=owner, approval_id=review.id, reason="")

    proposed = propose_listing_from_marketing_review(db_session, settings, approval=review)
    assert proposed is not None and proposed.action_type == "publish_listing"
    assert proposed.status == "pending"
    payload = proposed.payload
    assert payload["price"] == "24.00" and payload["product_id"] == prod["id"]
    assert set(payload["deliverable_ids"]) == {str(f.id) for f in product_files}
    assert payload["image_deliverable_id"] is not None
    # Idempotent: approving twice does not create a second proposal.
    again = propose_listing_from_marketing_review(db_session, settings, approval=review)
    assert again.id == proposed.id
    assert stripe.calls == []


def test_preflight_reports_configuration_and_services(settings, migrated_db, stripe):
    from app.cli import preflight

    checks = {c.name: c for c in preflight.run(settings)}
    assert checks["configuration"].ok
    assert checks["database migrations"].ok, checks["database migrations"].detail
    assert checks["stripe key"].ok and "test mode" in checks["stripe key"].detail
    assert checks["stripe webhook secret"].ok
    assert checks["storage"].ok and checks["email"].ok  # local testing modes
    # Read-only: no Stripe writes happened.
    assert all(c[0] == "GET" for c in stripe.calls)
    if "row-level security role" in checks:
        assert checks["row-level security role"].detail


# --- PostgreSQL: the whole buyer flow under a NOBYPASSRLS application role ----------

APP_ROLE = "solo_app_storefront_test"


@pytest.fixture
def rls_app_role(app, db_session):
    """Make every API connection run as a non-superuser NOBYPASSRLS role,
    with exactly the grants deploy/supabase_setup.sql gives `solo_app`."""
    from sqlalchemy import event, text
    from sqlalchemy.engine import make_url

    if make_url(app.state.settings.database_url).get_backend_name() != "postgresql":
        pytest.skip("RLS role test requires PostgreSQL")
    sql = (__import__("pathlib").Path(__file__).resolve().parents[2] / "deploy" / "supabase_setup.sql").read_text()
    sql = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
    grants = [s.strip() for s in sql.split(";") if s.strip().upper().startswith("GRANT")]
    assert len(grants) >= 5
    db_session.execute(text(
        f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN "
        f"CREATE ROLE {APP_ROLE} NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$;"
    ))
    for g in grants:
        db_session.execute(text(g.replace("solo_app", APP_ROLE)))
    db_session.commit()
    engine = app.state.engine
    engine.dispose()

    @event.listens_for(engine, "connect")
    def _set_role(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute(f"SET ROLE {APP_ROLE}")
        cur.close()
        dbapi_conn.commit()

    yield
    event.remove(engine, "connect", _set_role)
    engine.dispose()


def test_buyer_flow_works_under_rls_app_role(rls_app_role, client, owner_headers, stripe, outbox, db_session):
    biz = _business(client, owner_headers, "rls-shop")
    _clear_stop(client, owner_headers)
    files = _deliverables(client, owner_headers, biz)
    listing = _publish(client, owner_headers, biz, files[:1])
    assert client.get(f"/store/{listing['slug']}").status_code == 200
    assert client.get(f"/store/{listing['slug']}/image").status_code == 404  # no image chosen
    assert client.post(f"/store/{listing['slug']}/checkout", follow_redirects=False).status_code == 303
    res = _post_webhook(client, _event("evt_rls", "checkout.session.completed", _session_obj(listing, biz)))
    assert res.json()["outcome"] == "order_created", res.text
    link = re.search(r"http://testserver(/d/\S+)", outbox[0].text).group(1)
    assert client.get(f"{link}/{files[0]['id']}").status_code == 200
    charge = {"id": "ch_for_pi_1", "payment_intent": "pi_1", "amount_refunded": 2400,
              "metadata": {"business_id": biz, "listing_id": listing["id"]}}
    assert _post_webhook(client, _event("evt_rls_r", "charge.refunded", charge)).json()["outcome"] == "refund_recorded"
    assert client.get(link).status_code == 410
