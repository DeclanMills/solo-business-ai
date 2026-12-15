"""Storefront & Orders page (Milestone 10).

Shows live listings, real Stripe orders and delivery state. Publishing and
unpublishing always create Approval Inbox requests; nothing goes live from here
directly.
"""

from decimal import Decimal, InvalidOperation

import streamlit as st

from api_client import ApiClientError, DashboardApiClient


def _money(amount: str | None, currency: str | None) -> str:
    if amount is None:
        return "—"
    return f"{currency or ''} {amount}".strip()


def page_storefront(client: DashboardApiClient, biz: dict) -> None:
    st.header("Storefront & Orders")
    st.caption(
        "Approved products sell through Stripe Checkout; buyers receive an expiring "
        "download link by email automatically. Revenue, Stripe fees and refunds are "
        "booked into the finance ledger from verified Stripe webhooks only."
    )
    bid = biz["id"]
    try:
        listings = client.list_listings(bid)
        orders = client.list_orders(bid)
    except ApiClientError as exc:
        st.error(exc.detail)
        return

    tab_listings, tab_orders, tab_new = st.tabs(["Listings", "Orders", "Propose a listing"])

    with tab_listings:
        if not listings:
            st.info(
                "No listings yet. When you approve a Marketing assets review, the platform "
                "proposes a listing in the Approval Inbox automatically."
            )
        for item in listings:
            with st.container(border=True):
                st.write(
                    f"**{item['title']}** — `{item['status']}` · "
                    f"{_money(item['price'], item['currency'])}"
                )
                if item.get("url"):
                    st.markdown(f"Public page: [{item['url']}]({item['url']})")
                st.caption(
                    f"Stripe product `{item['stripe_product_id']}` · price `{item['stripe_price_id']}` "
                    f"· {len(item['deliverable_ids'])} file(s)"
                )
                if item["status"] == "live":
                    reason = st.text_input("Reason (optional)", key=f"unpub_reason_{item['id']}")
                    if st.button("Request unpublish", key=f"unpub_{item['id']}"):
                        try:
                            client.propose_unpublish(bid, item["id"], reason.strip() or None)
                            st.success("Unpublish request added to the Approval Inbox.")
                        except ApiClientError as exc:
                            st.error(exc.detail)

    with tab_orders:
        if not orders:
            st.info("No orders yet.")
        else:
            gross: dict[str, Decimal] = {}
            for o in orders:
                net = Decimal(o["amount_total"]) - Decimal(o["amount_refunded"])
                gross[o["currency"]] = gross.get(o["currency"], Decimal("0")) + net
            st.metric("Orders", len(orders))
            st.write("Net sales after refunds: " + " · ".join(f"{c} {v}" for c, v in sorted(gross.items())))
        for o in orders:
            with st.container(border=True):
                st.write(
                    f"**{_money(o['amount_total'], o['currency'])}** · `{o['status']}` · "
                    f"delivery `{o['delivery_status']}` · {o.get('customer_email') or 'no email'}"
                )
                st.caption(
                    f"Paid {o['paid_at']} · fee {_money(o.get('fee_amount'), o.get('fee_currency'))} · "
                    f"refunded {_money(o['amount_refunded'], o['currency'])} · session `{o['stripe_checkout_session_id']}`"
                )
                if o.get("delivery_error"):
                    st.warning(o["delivery_error"])
                if o["status"] != "refunded":
                    label = "Resend download link" if o["delivery_status"] == "sent" else "Deliver now"
                    if st.button(label, key=f"deliver_{o['id']}"):
                        try:
                            res = client.retry_delivery(bid, o["id"])
                            if res["status"] == "sent":
                                st.success("Download link sent. Older links were revoked.")
                                if res.get("download_url"):
                                    st.code(res["download_url"])
                                    st.caption("Shown because EMAIL_PROVIDER=console (local testing).")
                            else:
                                st.warning(f"{res['status']}: {res.get('detail')}")
                        except ApiClientError as exc:
                            st.error(exc.detail)

    with tab_new:
        try:
            deliverables = client.list_deliverables(bid)
        except ApiClientError as exc:
            st.error(exc.detail)
            return
        sellable = [d for d in deliverables if d["validation_status"] == "passed"
                    and d["approval_status"] != "rejected" and d["generator_key"] != "marketing_assets"]
        images = [d for d in deliverables if d["mime_type"].startswith("image/")
                  and d["validation_status"] == "passed"]
        if not sellable:
            st.info("No QA-passed deliverables to sell yet.")
            return
        with st.form("propose_listing"):
            title = st.text_input("Title")
            headline = st.text_input("Headline (optional)")
            description = st.text_area("Description")
            bullets = st.text_area("Bullet points (one per line, optional)")
            c1, c2 = st.columns(2)
            price = c1.text_input("Price", value="")
            currency = c2.text_input("Currency", value=biz.get("currency") or "GBP")
            files = st.multiselect(
                "Files the buyer receives",
                options=[d["id"] for d in sellable],
                format_func=lambda i: next(f"{d['file_name']} ({d['approval_status']})" for d in sellable if d["id"] == i),
            )
            image = st.selectbox(
                "Preview image (optional)",
                options=[""] + [d["id"] for d in images],
                format_func=lambda i: "None" if not i else next(d["file_name"] for d in images if d["id"] == i),
            )
            submitted = st.form_submit_button("Send to Approval Inbox", type="primary")
        if submitted:
            try:
                Decimal(price)
            except (InvalidOperation, ValueError):
                st.error("Enter a price like 24.00")
                return
            payload = {
                "title": title.strip(),
                "headline": headline.strip() or None,
                "description": description.strip(),
                "bullet_points": [b.strip() for b in bullets.splitlines() if b.strip()],
                "price": price.strip(),
                "currency": currency.strip().upper(),
                "deliverable_ids": files,
                "image_deliverable_id": image or None,
            }
            try:
                res = client.propose_listing(bid, payload)
                st.success("Listing proposal added to the Approval Inbox." if res["created"]
                           else "An identical proposal already exists.")
            except ApiClientError as exc:
                st.error(exc.detail)
