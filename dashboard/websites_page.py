"""Websites page (Milestone 11).

Each business gets its own AI-built website. The Website Agent drafts a
version; publishing it and attaching custom domains always go through the
Approval Inbox. Previews here are rendered by the API and shown in a sandboxed
iframe; they are not public.
"""

import streamlit as st
import streamlit.components.v1 as components

from api_client import ApiClientError, DashboardApiClient

PREVIEW_PAGES = ["home", "products", "about", "contact", "refunds", "terms", "privacy"]
CHECK_LABELS = {
    "unchecked": "not checked yet",
    "failed": "DNS not pointing here yet",
    "dns_ok": "DNS ok, HTTPS not serving yet",
    "live": "live over HTTPS",
}


def _versions_tab(client: DashboardApiClient, bid: str, overview: dict) -> None:
    versions = overview["versions"]
    if not versions:
        st.info(
            "No website yet. The Portfolio Manager assigns the Website Agent automatically once this "
            "business's first product is live, or you can request a design below."
        )
        return
    labels = {f"v{v['version']} · {v['status']}" + (f" · {v['display_name']}" if v.get("display_name") else ""): v
              for v in versions}
    default = next((i for i, v in enumerate(versions) if v["status"] in ("pending", "draft")), 0)
    choice = st.selectbox("Version", list(labels), index=default, key=f"web_ver_{bid}")
    version = labels[choice]
    page = st.radio("Page", PREVIEW_PAGES, horizontal=True, key=f"web_page_{bid}")
    try:
        preview = client.website_preview(bid, version["id"], page)
    except ApiClientError as exc:
        st.error(exc.detail)
        return
    st.caption("Preview only (not indexed, links are not live). Legal pages are templates for your review.")
    components.html(preview["html"], height=720, scrolling=True)
    if version["status"] == "pending":
        st.warning("This version is waiting in the Approval Inbox. Approving it makes it the live site.")
    elif version["status"] == "draft":
        if st.button("Propose this version for publishing", key=f"web_propose_{version['id']}"):
            try:
                ref = client.propose_website_version(bid, version["id"])
                st.success(f"Approval request created ({ref['approval_id'][:8]}…). Approve it in the Approval Inbox.")
            except ApiClientError as exc:
                st.error(exc.detail)


def _redesign_tab(client: DashboardApiClient, bid: str, overview: dict) -> None:
    if overview.get("open_task_id"):
        st.info(f"A Website Agent task is already open ({overview['open_task_status']}).")
        return
    notes = st.text_area("What should change? (optional)", key=f"web_notes_{bid}", max_chars=2000)
    if st.button("Request a redesign", key=f"web_redesign_{bid}"):
        try:
            task = client.request_website_redesign(bid, notes.strip() or None)
            st.success(f"Queued for the Website Agent ({task['task_id'][:8]}…). The new version will need approval.")
        except ApiClientError as exc:
            st.error(exc.detail)


def _dns_block(dns: dict) -> None:
    for rec in dns.get("records", []):
        st.code(f"{rec['type']:6} {rec['name']}  ->  {rec['value']}", language="text")
    for step in dns.get("steps", []):
        st.markdown(f"- {step}")


def _domains_tab(client: DashboardApiClient, bid: str, overview: dict) -> None:
    if not overview.get("cname_target"):
        st.warning("SITE_CNAME_TARGET is not set on the API, so DNS instructions show a placeholder target.")
    for dom in overview["domains"]:
        if dom["status"] == "removed":
            continue
        with st.container(border=True):
            primary = " · primary" if dom["is_primary"] else ""
            st.write(f"**{dom['hostname']}** — `{dom['status']}`{primary}")
            checked = dom.get("last_checked_at") or "never"
            st.caption(f"Status check: {CHECK_LABELS.get(dom['check_status'], dom['check_status'])} "
                       f"(last checked {checked})")
            if dom["check_detail"].get("detail"):
                st.caption(dom["check_detail"]["detail"])
            cols = st.columns(3)
            if cols[0].button("Check DNS / HTTPS", key=f"dom_check_{dom['id']}"):
                try:
                    res = client.check_domain(bid, dom["id"])
                    st.success(f"Result: {CHECK_LABELS.get(res['check_status'], res['check_status'])}")
                except ApiClientError as exc:
                    st.error(exc.detail)
            if cols[1].button("Show DNS instructions", key=f"dom_dns_{dom['id']}"):
                try:
                    _dns_block(client.domain_dns(bid, dom["id"]))
                except ApiClientError as exc:
                    st.error(exc.detail)
            if cols[2].button("Remove", key=f"dom_rm_{dom['id']}"):
                try:
                    client.remove_domain(bid, dom["id"])
                    st.success("Removed. The hostname stops routing immediately.")
                except ApiClientError as exc:
                    st.error(exc.detail)
    st.subheader("Add a custom domain")
    host = st.text_input("Hostname (e.g. www.example.com)", key=f"dom_new_{bid}")
    primary = st.checkbox("Make this the primary site address", value=True, key=f"dom_primary_{bid}")
    if st.button("Request domain", key=f"dom_add_{bid}") and host.strip():
        try:
            res = client.add_domain(bid, host.strip(), primary)
            st.success("Approval request created. Point DNS as below, approve it, then run a status check.")
            _dns_block(res["dns"])
        except ApiClientError as exc:
            st.error(exc.detail)


def page_websites(client: DashboardApiClient, biz: dict) -> None:
    st.header("Websites")
    st.caption(
        "The Website Agent builds a themed site from this business's real data and live products. "
        "Publishing a version and attaching a domain both need your approval; rejecting a new version "
        "keeps the current site live."
    )
    bid = biz["id"]
    try:
        overview = client.website_overview(bid)
    except ApiClientError as exc:
        st.error(exc.detail)
        return
    if overview.get("live_version"):
        st.success(f"Live: v{overview['live_version']} at {overview['live_url']}")
        if overview.get("section_url") and overview["section_url"] != overview["live_url"]:
            st.caption(f"Also reachable at {overview['section_url']}")
    else:
        st.info("No live website yet.")
    tab_versions, tab_redesign, tab_domains = st.tabs(["Versions & preview", "Redesign", "Domains"])
    with tab_versions:
        _versions_tab(client, bid, overview)
    with tab_redesign:
        _redesign_tab(client, bid, overview)
    with tab_domains:
        _domains_tab(client, bid, overview)
