"""Milestone 11: AI-built business websites, approval-gated publishing, custom
domains with Host routing, isolation, and site-based checkout/download URLs.

All external calls use fake transports (Stripe, DNS, HTTPS)."""

import re
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select

from app.agents.mock_client import OfflineMockModelClient
from app.agents.worker import run_worker_once
from app.db.models import AgentRun, Approval, Task, WebsiteVersion
from app.db.scope import business_scope
from app.websites import render
from app.websites.domains import DomainError, check_domain, dns_instructions, normalize_hostname
from app.websites.spec import WebsiteSpecError, validate_spec
from tests.test_storefront_payments import (  # noqa: F401 - fixtures re-used
    FakeStripe,
    _business,
    _clear_stop,
    _deliverables,
    _event,
    _post_webhook,
    _session_obj,
    outbox,
    rls_app_role,
    stripe,
)
from tests.test_storefront_payments import WEBHOOK_SECRET


@pytest.fixture
def settings(make_settings, tmp_path):
    return make_settings(
        agent_provider="mock",
        agent_execution_enabled=True,
        external_actions_enabled=True,
        stripe_secret_key="sk_test_fake",
        stripe_webhook_secret=WEBHOOK_SECRET,
        public_base_url="http://testserver",
        deliverables_storage_dir=str(tmp_path / "files"),
        email_provider="console",
        storage_backend="local",
        email_reply_to="help@shop-owner.example",
    )


def _spec(name="Shop Co", **brand) -> dict:
    return {
        "brand": {"display_name": name, "tagline": "Useful tools", "logo_text": name, "logo_mark": "S",
                  "primary_color": "#1f4b99", "accent_color": "#f2a541", "theme": "light",
                  "font_pairing": "modern_sans", "tone": "plain", **brand},
        "home": {"hero_headline": f"{name} tools", "hero_subheadline": "Spreadsheets for trades.",
                 "cta_text": "See the products",
                 "sections": [{"heading": "What you get", "body": "Templates.", "bullets": ["Quotes"]}]},
        "about": {"heading": "About", "body": "We make templates."},
        "contact_intro": "Questions? Get in touch.",
        "legal": {k: {"heading": k.title(), "body": f"{k} draft"} for k in ("refunds", "terms", "privacy")},
        "seo": {"meta_description": "Templates for trades", "keywords": ["templates"]},
    }


def _publish(client, headers, biz, files, title="Job Manager Pro") -> dict:
    res = client.post(f"/api/v1/businesses/{biz}/storefront/listings/propose", headers=headers,
                      json={"title": title, "headline": "Run every job", "description": "Quotes and invoices.",
                            "bullet_points": ["Quotes"], "price": "24.00", "currency": "GBP",
                            "deliverable_ids": [f["id"] for f in files]})
    assert res.status_code == 201, res.text
    res = client.post(f"/api/v1/approvals/{res.json()['approval_id']}/approve", headers=headers, json={"reason": "ok"})
    assert res.json()["execution_status"] == "executed", res.text
    rows = client.get(f"/api/v1/businesses/{biz}/storefront/listings", headers=headers).json()
    return next(r for r in rows if r["title"] == title)


def _run_website_task(app, settings) -> None:
    for _ in range(4):
        result = run_worker_once(app.state.session_factory, settings, model_client=OfflineMockModelClient())
        if result.agent_role == "website" or result.status == "idle":
            break
    assert result.agent_role == "website", result


def _pending_website_approval(client, headers, biz) -> str:
    rows = client.get("/api/v1/approvals", headers=headers,
                      params={"status": "pending", "business_id": biz}).json()
    ids = [r["id"] for r in rows if r["action_type"] == "publish_website"]
    assert len(ids) == 1, rows
    return ids[0]


def _live_site(app, settings, client, headers, slug="shop") -> tuple[str, dict, list[dict]]:
    """Business with one live listing and a live AI-built website (v1)."""
    biz = _business(client, headers, slug)
    _clear_stop(client, headers)
    files = _deliverables(client, headers, biz)
    listing = _publish(client, headers, biz, files[:1])
    _run_website_task(app, settings)
    approval_id = _pending_website_approval(client, headers, biz)
    res = client.post(f"/api/v1/approvals/{approval_id}/approve", headers=headers, json={"reason": "ok"})
    assert res.json()["execution_status"] == "executed", res.text
    return biz, listing, files


def _attach_domain(app, client, headers, biz, host, *, live=True) -> dict:
    res = client.post(f"/api/v1/businesses/{biz}/website/domains", headers=headers,
                      json={"hostname": host, "make_primary": True})
    assert res.status_code == 201, res.text
    body = res.json()
    res = client.post(f"/api/v1/approvals/{body['approval']['approval_id']}/approve", headers=headers, json={"reason": "ok"})
    assert res.json()["execution_status"] == "executed", res.text
    if live:
        app.state.domain_resolver = lambda h: ["203.0.113.10"]
        app.state.domain_http_transport = httpx.MockTransport(lambda r: httpx.Response(200, text="User-agent: *"))
        res = client.post(f"/api/v1/businesses/{biz}/website/domains/{body['domain']['id']}/check", headers=headers)
        assert res.json()["check_status"] == "live", res.text
    return body


# --- Unit: spec, rendering, domains --------------------------------------------------

def test_spec_is_strict_and_sanitised():
    spec = _spec()
    spec["brand"]["display_name"] = "<b>Shop</b>\x00 Co"
    spec["about"]["body"] = "Line one<script>alert(1)</script>\nLine two"
    out = validate_spec(spec)
    assert out.brand.display_name == "Shop Co"
    assert "<" not in out.about.body and "Line two" in out.about.body
    for bad in ({"primary_color": "red"}, {"primary_color": "#12345g"}, {"font_pairing": "comic"}):
        with pytest.raises(WebsiteSpecError):
            validate_spec(_spec(**bad))
    extra = _spec()
    extra["testimonials"] = [{"quote": "Great"}]
    with pytest.raises(WebsiteSpecError):
        validate_spec(extra)


@pytest.mark.parametrize("claim", ["Loved by 1,200+ happy customers", "Rated 4.9/5", "★★★★★",
                                   "As seen on TV", "Our testimonials"])
def test_spec_rejects_invented_social_proof(claim):
    spec = _spec()
    spec["home"]["hero_subheadline"] = claim
    with pytest.raises(WebsiteSpecError, match="social proof"):
        validate_spec(spec)


def test_render_escapes_everything_and_marks_legal_templates():
    spec = validate_spec(_spec(name='Tom & "Jerry\'s"')).model_dump(mode="json")
    spec["home"]["hero_headline"] = '"><img src=x onerror=alert(1)>'  # bypass validation on purpose
    html = render.home_page(spec, [], prefix="/s/x", canonical="https://e.example")
    assert "<img src=x" not in html and "&quot;&gt;&lt;img" in html
    assert "Tom &amp; &quot;Jerry&#x27;s&quot;" in html
    legal = render.legal_page(spec, "refunds", prefix="", canonical="https://e.example")
    assert "Template" in legal and "awaiting the owner&#x27;s review" in legal


def test_hostname_validation_and_dns_instructions(make_settings):
    s = make_settings(public_base_url="https://app.example.com", site_cname_target="abc.up.railway.app")
    assert normalize_hostname("HTTPS://Shop.Example.COM./path", s) == "shop.example.com"
    for bad in ("203.0.113.5", "localhost", "app.example.com", "no-dot", "bad_host.example", "-x.example.com"):
        with pytest.raises(DomainError):
            normalize_hostname(bad, s)
    dns = dns_instructions("www.shop.example", s)
    assert dns["records"] == [{"type": "CNAME", "name": "www.shop.example", "value": "abc.up.railway.app"}]
    assert any("apex" in n for n in dns_instructions("shop.example", s)["steps"])


def test_domain_check_is_read_only_probe():
    def no_dns(_h):
        raise OSError("nxdomain")

    assert check_domain("a.example", resolver=no_dns)["check_status"] == "failed"
    calls = []

    def handler(request):
        calls.append((request.method, str(request.url)))
        return httpx.Response(404)

    res = check_domain("a.example", resolver=lambda h: ["203.0.113.1"], transport=httpx.MockTransport(handler))
    assert res["check_status"] == "dns_ok" and res["http_status"] == 404
    assert calls == [("GET", "https://a.example/robots.txt")]


# --- Agent + approval gating + versioning ---------------------------------------------

def test_first_live_product_queues_website_agent_and_publish_needs_approval(
        app, client, owner_headers, stripe, settings, db_session):
    biz = _business(client, owner_headers, "shop")
    _clear_stop(client, owner_headers)
    files = _deliverables(client, owner_headers, biz)
    assert client.get("/s/shop").status_code == 404
    listing = _publish(client, owner_headers, biz, files[:1])
    overview = client.get(f"/api/v1/businesses/{biz}/website", headers=owner_headers).json()
    assert overview["open_task_id"] and overview["versions"] == [] and overview["live_url"] is None
    # A second live product does not queue another website task.
    _publish(client, owner_headers, biz, files[:1], title="Second product")
    with business_scope(db_session, UUID(biz)) as scoped:
        tasks = db_session.execute(scoped.select(Task).where(Task.assigned_agent == "website")).scalars().all()
    assert len(tasks) == 1

    _run_website_task(app, settings)
    with business_scope(db_session, UUID(biz)) as scoped:
        run = db_session.execute(scoped.select(AgentRun).where(AgentRun.agent_role == "website")).scalar_one()
        version = db_session.execute(scoped.select(WebsiteVersion)).scalar_one()
    assert run.status == "awaiting_approval"
    assert version.status == "pending" and version.version == 1
    assert version.spec["brand"]["display_name"] == "Biz shop"  # real business data only
    assert "Job Manager Pro" in version.spec["home"]["sections"][0]["bullets"]
    # Not public until approved; the owner can preview it.
    assert client.get("/s/shop").status_code == 404
    preview = client.get(f"/api/v1/businesses/{biz}/website/versions/{version.id}/preview",
                         headers=owner_headers, params={"page": "refunds"}).json()
    assert "Template" in preview["html"]

    approval_id = _pending_website_approval(client, owner_headers, biz)
    assert client.post(f"/api/v1/approvals/{approval_id}/approve", headers=owner_headers,
                       json={"reason": "ok"}).json()["execution_status"] == "executed"
    home = client.get("/s/shop")
    assert home.status_code == 200 and "Biz shop" in home.text
    assert 'href="/s/shop/p/' in home.text and "noindex" not in home.text
    catalogue = client.get("/s/shop/products").text
    assert "Job Manager Pro" in catalogue and "Second product" in catalogue
    page = client.get(f"/s/shop/p/{listing['slug']}")
    assert page.status_code == 200 and f'action="/s/shop/p/{listing["slug"]}/checkout"' in page.text
    for path in ("/s/shop/about", "/s/shop/contact", "/s/shop/legal/terms"):
        assert client.get(path).status_code == 200, path
    assert "help@shop-owner.example" in client.get("/s/shop/contact").text
    assert client.get("/s/shop/legal/other").status_code == 404
    # Legacy product URL keeps working and now redirects to the business site.
    res = client.get(f"/store/{listing['slug']}", follow_redirects=False)
    assert res.status_code == 302 and res.headers["location"] == f"http://testserver/s/shop/p/{listing['slug']}"
    overview = client.get(f"/api/v1/businesses/{biz}/website", headers=owner_headers).json()
    assert overview["live_version"] == 1 and overview["live_url"] == "http://testserver/s/shop"


def test_unpublished_listing_is_not_in_catalogue_or_sitemap(app, client, owner_headers, stripe, settings):
    biz, listing, _files = _live_site(app, settings, client, owner_headers)
    sitemap = client.get("/s/shop/sitemap.xml")
    assert sitemap.headers["content-type"].startswith("application/xml")
    locs = re.findall(r"<loc>([^<]+)</loc>", sitemap.text)
    assert "http://testserver/s/shop/" in locs and f"http://testserver/s/shop/p/{listing['slug']}" in locs
    assert "http://testserver/s/shop/legal/privacy" in locs
    robots = client.get("/s/shop/robots.txt").text
    assert "Sitemap: http://testserver/s/shop/sitemap.xml" in robots and "Disallow: /s/shop/d/" in robots
    res = client.post(f"/api/v1/businesses/{biz}/storefront/listings/{listing['id']}/unpublish",
                      headers=owner_headers, json={})
    client.post(f"/api/v1/approvals/{res.json()['approval_id']}/approve", headers=owner_headers, json={"reason": "ok"})
    assert listing["slug"] not in client.get("/s/shop/sitemap.xml").text
    assert listing["title"] not in client.get("/s/shop/products").text
    assert client.get(f"/s/shop/p/{listing['slug']}").status_code == 404


def test_rejecting_a_redesign_keeps_the_live_version(app, client, owner_headers, stripe, settings, db_session):
    biz, _listing, _files = _live_site(app, settings, client, owner_headers)
    res = client.post(f"/api/v1/businesses/{biz}/website/redesign", headers=owner_headers,
                      json={"notes": "Darker, more premium"})
    assert res.status_code == 201, res.text
    # Only one open website task at a time.
    assert client.post(f"/api/v1/businesses/{biz}/website/redesign", headers=owner_headers,
                       json={}).status_code == 409
    _run_website_task(app, settings)
    approval_id = _pending_website_approval(client, owner_headers, biz)
    res = client.post(f"/api/v1/approvals/{approval_id}/reject", headers=owner_headers, json={"reason": "no"})
    assert res.status_code == 200
    overview = client.get(f"/api/v1/businesses/{biz}/website", headers=owner_headers).json()
    statuses = {v["version"]: v["status"] for v in overview["versions"]}
    assert statuses == {1: "live", 2: "draft"} and overview["live_version"] == 1
    assert client.get("/s/shop").status_code == 200

    # The owner can re-submit the draft later; publishing supersedes v1 atomically.
    v2 = next(v for v in overview["versions"] if v["version"] == 2)
    res = client.post(f"/api/v1/businesses/{biz}/website/versions/{v2['id']}/propose", headers=owner_headers)
    assert res.status_code == 201, res.text
    assert client.post(f"/api/v1/businesses/{biz}/website/versions/{v2['id']}/propose",
                       headers=owner_headers).status_code == 409
    client.post(f"/api/v1/approvals/{res.json()['approval_id']}/approve", headers=owner_headers, json={"reason": "ok"})
    overview = client.get(f"/api/v1/businesses/{biz}/website", headers=owner_headers).json()
    assert {v["version"]: v["status"] for v in overview["versions"]} == {1: "superseded", 2: "live"}


def test_publish_is_blocked_when_external_actions_disabled(
        app, client, owner_headers, stripe, settings, make_settings, db_session, monkeypatch):
    biz, _listing, _files = _live_site(app, settings, client, owner_headers)
    client.post(f"/api/v1/businesses/{biz}/website/redesign", headers=owner_headers, json={})
    _run_website_task(app, settings)
    approval_id = _pending_website_approval(client, owner_headers, biz)
    monkeypatch.setattr(app.state.settings, "external_actions_enabled", False)
    res = client.post(f"/api/v1/approvals/{approval_id}/approve", headers=owner_headers, json={"reason": "ok"})
    assert res.json()["execution_status"] != "executed"
    overview = client.get(f"/api/v1/businesses/{biz}/website", headers=owner_headers).json()
    assert overview["live_version"] == 1


def test_website_task_daily_cap(app, client, owner_headers, stripe, make_settings, settings, db_session):
    from app.websites.service import WebsiteError, queue_website_task

    biz = _business(client, owner_headers, "capped")
    capped = make_settings(max_website_tasks_per_business_per_day=1)
    queue_website_task(db_session, capped, business_id=UUID(biz), title="t", description="d",
                       actor_type="owner", actor_id="o")
    with business_scope(db_session, UUID(biz)) as scoped:
        db_session.execute(scoped.select(Task)).scalars().first().status = "cancelled"
        db_session.commit()
    with pytest.raises(WebsiteError, match="limit"):
        queue_website_task(db_session, capped, business_id=UUID(biz), title="t", description="d",
                           actor_type="owner", actor_id="o")


def test_invalid_agent_spec_never_creates_a_version(app, client, owner_headers, settings, db_session):
    from app.agents.models import TurnResult

    class BadWebsiteClient(OfflineMockModelClient):
        def run_turn(self, request):
            result = super().run_turn(request)
            spec = dict(result.website_spec)
            spec["home"] = {**spec["home"], "hero_subheadline": "Trusted by 5000 customers ★★★★★"}
            return TurnResult(**{**result.__dict__, "website_spec": spec})

    biz = _business(client, owner_headers, "bad")
    _clear_stop(client, owner_headers)
    client.post(f"/api/v1/businesses/{biz}/website/redesign", headers=owner_headers, json={})
    result = run_worker_once(app.state.session_factory, settings, model_client=BadWebsiteClient())
    assert result.agent_role == "website"
    with business_scope(db_session, UUID(biz)) as scoped:
        assert db_session.execute(scoped.select(WebsiteVersion)).first() is None
        run = db_session.execute(scoped.select(AgentRun)).scalar_one()
        assert "social proof" in (run.error_message or "")
        assert not db_session.execute(
            scoped.select(Approval).where(Approval.action_type == "publish_website")).first()


# --- Domains, Host routing, isolation ------------------------------------------------

def test_host_routing_confines_each_domain_to_its_business(app, client, owner_headers, stripe, settings):
    biz_a, listing_a, _ = _live_site(app, settings, client, owner_headers, "shop-a")
    biz_b, listing_b, _ = _live_site(app, settings, client, owner_headers, "shop-b")
    _attach_domain(app, client, owner_headers, biz_a, "www.shop-a.example")
    on_a = {"Host": "www.shop-a.example"}

    home = client.get("/", headers=on_a)
    assert home.status_code == 200 and "Biz shop-a" in home.text and 'href="/p/' in home.text
    assert '<link rel="canonical" href="https://www.shop-a.example/">' in home.text
    assert client.get(f"/p/{listing_a['slug']}", headers=on_a).status_code == 200
    # Nothing from business B (or the platform) is reachable on A's domain.
    assert client.get(f"/p/{listing_b['slug']}", headers=on_a).status_code == 404
    assert client.post(f"/p/{listing_b['slug']}/checkout", headers=on_a).status_code == 404
    assert client.get("/s/shop-b", headers=on_a).status_code == 404
    assert client.get(f"/store/{listing_b['slug']}", headers=on_a).status_code == 404
    assert client.get("/api/v1/businesses", headers={**on_a, **owner_headers}).status_code == 404
    assert client.get("/api/v1/health", headers=on_a).status_code == 404
    assert "https://www.shop-a.example/p/" in client.get("/sitemap.xml", headers=on_a).text
    assert "Disallow: /d/" in client.get("/robots.txt", headers=on_a).text
    # Cross-business section paths are 404 on the shared domain as well.
    assert client.get(f"/s/shop-a/p/{listing_b['slug']}").status_code == 404
    # Unknown hosts get no site.
    assert client.get("/", headers={"Host": "unknown.example"}).status_code == 404
    # Once A's primary domain is live, its section links/canonical point at the domain.
    assert '<link rel="canonical" href="https://www.shop-a.example/">' in client.get("/s/shop-a").text
    res = client.get(f"/store/{listing_a['slug']}", follow_redirects=False)
    assert res.headers["location"] == f"https://www.shop-a.example/p/{listing_a['slug']}"
    # A hostname can belong to one business only.
    res = client.post(f"/api/v1/businesses/{biz_b}/website/domains", headers=owner_headers,
                      json={"hostname": "www.shop-a.example"})
    assert res.status_code == 409

    # Removing the domain stops routing immediately.
    domain = client.get(f"/api/v1/businesses/{biz_a}/website", headers=owner_headers).json()["domains"][0]
    assert client.delete(f"/api/v1/businesses/{biz_a}/website/domains/{domain['id']}",
                         headers=owner_headers).json()["status"] == "removed"
    assert client.get("/", headers=on_a).status_code == 404


def test_domain_rejection_and_pending_domain_does_not_route(app, client, owner_headers, stripe, settings):
    biz, _l, _f = _live_site(app, settings, client, owner_headers)
    res = client.post(f"/api/v1/businesses/{biz}/website/domains", headers=owner_headers,
                      json={"hostname": "shop.example.org"})
    body = res.json()
    assert body["domain"]["status"] == "pending_approval" and body["dns"]["records"][0]["type"] == "CNAME"
    assert client.get("/", headers={"Host": "shop.example.org"}).status_code == 404
    client.post(f"/api/v1/approvals/{body['approval']['approval_id']}/reject", headers=owner_headers,
                json={"reason": "typo"})
    domains = client.get(f"/api/v1/businesses/{biz}/website", headers=owner_headers).json()["domains"]
    assert domains[0]["status"] == "rejected"
    assert client.get("/", headers={"Host": "shop.example.org"}).status_code == 404
    assert client.post(f"/api/v1/businesses/{biz}/website/domains", headers=owner_headers,
                       json={"hostname": "10.0.0.1"}).status_code == 422


def test_paused_business_site_is_unavailable_and_cannot_check_out(app, client, owner_headers, stripe, settings):
    biz, listing, _f = _live_site(app, settings, client, owner_headers)
    assert client.post(f"/api/v1/businesses/{biz}/pause", headers=owner_headers,
                       json={"reason": "Holiday"}).status_code == 200
    before = len(stripe.calls)
    for path in ("/s/shop", "/s/shop/products", f"/s/shop/p/{listing['slug']}"):
        res = client.get(path)
        assert res.status_code == 503 and "not available" in res.text, path
    assert client.post(f"/s/shop/p/{listing['slug']}/checkout").status_code == 503
    assert client.post(f"/store/{listing['slug']}/checkout").status_code == 409
    assert len(stripe.calls) == before  # no checkout session was created


def test_checkout_and_download_urls_use_the_business_site(app, client, owner_headers, stripe, outbox, settings):
    biz, listing, files = _live_site(app, settings, client, owner_headers)
    res = client.post(f"/s/shop/p/{listing['slug']}/checkout", follow_redirects=False)
    assert res.status_code == 303
    form = [c for c in stripe.calls if c[1] == "/v1/checkout/sessions"][-1][2]
    assert form["success_url"] == f"http://testserver/s/shop/p/{listing['slug']}/thanks?session_id={{CHECKOUT_SESSION_ID}}"
    assert form["cancel_url"] == f"http://testserver/s/shop/p/{listing['slug']}"

    _attach_domain(app, client, owner_headers, biz, "shop.example.net")
    client.post(f"/p/{listing['slug']}/checkout", headers={"Host": "shop.example.net"}, follow_redirects=False)
    form = [c for c in stripe.calls if c[1] == "/v1/checkout/sessions"][-1][2]
    assert form["success_url"].startswith(f"https://shop.example.net/p/{listing['slug']}/thanks?")
    assert client.get(f"/p/{listing['slug']}/thanks", headers={"Host": "shop.example.net"}).status_code == 200

    res = _post_webhook(client, _event("evt_site", "checkout.session.completed", _session_obj(listing, biz)))
    assert res.json()["outcome"] == "order_created", res.text
    path = re.search(r"https://shop\.example\.net(/d/\S+)", outbox[0].text).group(1)
    page = client.get(path, headers={"Host": "shop.example.net"})
    assert page.status_code == 200 and f'href="{path}/{files[0]["id"]}"' in page.text
    assert client.get(f"{path}/{files[0]['id']}", headers={"Host": "shop.example.net"}).status_code == 200
    # The same token is useless on another business's site.
    biz_b, _lb, _fb = _live_site(app, settings, client, owner_headers, "other")
    assert client.get(f"/s/other{path}").status_code == 404


def test_website_flow_under_rls_app_role(rls_app_role, app, client, owner_headers, stripe, outbox, settings):
    """PostgreSQL only: the whole flow as a NOBYPASSRLS role with the setup-script grants."""
    biz, listing, files = _live_site(app, settings, client, owner_headers)
    _attach_domain(app, client, owner_headers, biz, "rls.example.com")
    on_host = {"Host": "rls.example.com"}
    assert client.get("/", headers=on_host).status_code == 200
    assert listing["title"] in client.get("/products", headers=on_host).text
    assert client.get("/sitemap.xml", headers=on_host).status_code == 200
    assert client.post(f"/p/{listing['slug']}/checkout", headers=on_host, follow_redirects=False).status_code == 303
    res = _post_webhook(client, _event("evt_rls_site", "checkout.session.completed", _session_obj(listing, biz)))
    assert res.json()["outcome"] == "order_created", res.text
    path = re.search(r"https://rls\.example\.com(/d/\S+)", outbox[0].text).group(1)
    assert client.get(f"{path}/{files[0]['id']}", headers=on_host).status_code == 200
    overview = client.get(f"/api/v1/businesses/{biz}/website", headers=owner_headers).json()
    assert overview["live_url"] == "https://rls.example.com"


def test_preflight_reports_each_domain_read_only(app, client, owner_headers, stripe, settings):
    from app.cli import preflight

    assert preflight.check_domains(app.state.settings)[0].detail == "none attached"
    biz, _l, _f = _live_site(app, settings, client, owner_headers)
    _attach_domain(app, client, owner_headers, biz, "www.pre.example")
    calls = []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(200)

    checks = preflight.check_domains(app.state.settings, resolver=lambda h: ["203.0.113.9"],
                                     transport=httpx.MockTransport(handler))
    assert [(c.name, c.ok, c.required) for c in checks] == [("domain www.pre.example", True, False)]
    assert calls == ["GET"]
    failing = preflight.check_domains(app.state.settings, resolver=lambda h: (_ for _ in ()).throw(OSError()))
    assert not failing[0].ok and failing[0].detail.startswith("failed")
