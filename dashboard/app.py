"""Solo Business AI — Owner Dashboard (Streamlit).

Run locally:
    streamlit run app.py

Connects strictly to the FastAPI backend via HTTP using the owner's Bearer
token. Never accesses the database directly and never invents fake metrics.
"""

from datetime import datetime, timezone
import json
import os

import streamlit as st

from api_client import ApiClientError, DashboardApiClient, supabase_sign_in
from command_centre import page_command_centre
from storefront_page import page_storefront
from websites_page import page_websites

DEFAULT_API_URL = os.environ.get("API_BASE_URL", "http://127.0.0.1:8000")
# Optional Supabase email/password sign-in (public anon key only; never the
# service-role key). Without these, paste a token instead.
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip()
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "").strip()

st.set_page_config(
    page_title="Solo Business AI — Owner Dashboard",
    layout="wide",
)


def _format_currency_map(values: dict[str, str]) -> str:
    if not values:
        return "No entries yet"
    return " · ".join(f"{cur} {amt}" for cur, amt in sorted(values.items()))


def _get_client() -> DashboardApiClient:
    return DashboardApiClient(
        base_url=st.session_state.get("api_base_url", DEFAULT_API_URL),
        token=st.session_state.get("owner_token", ""),
    )


def _render_sign_in() -> None:
    with st.sidebar.expander("Sign in", expanded=not st.session_state.get("owner_token")):
        with st.form("supabase_sign_in"):
            email = st.text_input("Email")
            password = st.text_input("Password", type="password")
            submitted = st.form_submit_button("Sign in")
        if submitted:
            try:
                session = supabase_sign_in(SUPABASE_URL, SUPABASE_ANON_KEY, email.strip(), password)
            except ApiClientError as exc:
                st.error(exc.detail)
                return
            st.session_state["owner_token"] = session["access_token"]
            st.success("Signed in.")
            st.rerun()
        if st.session_state.get("owner_token") and st.button("Sign out"):
            st.session_state["owner_token"] = ""
            st.rerun()


def _render_sidebar() -> str:
    st.sidebar.title("Solo Business AI")
    st.sidebar.caption("Owner Control Panel")

    st.sidebar.text_input(
        "Backend API URL",
        value=st.session_state.get("api_base_url", DEFAULT_API_URL),
        key="api_base_url",
    )
    if SUPABASE_URL and SUPABASE_ANON_KEY:
        _render_sign_in()
    st.sidebar.text_input(
        "Owner Bearer Token",
        value=st.session_state.get("owner_token", ""),
        type="password",
        key="owner_token",
        help="Filled in by Sign in, or locally generate one in backend/ with: "
        "python -m app.cli.dev_token --minutes 60",
    )

    client = _get_client()
    try:
        health = client.health()
        st.sidebar.success(
            f"API: {health.get('status', 'ok')} · DB: {health.get('database', 'ok')}"
        )
    except ApiClientError as exc:
        st.sidebar.error(f"API unreachable: {exc.detail}")

    page = st.sidebar.radio(
        "Navigation",
        [
            "AI Command Centre",
            "Portfolio Overview",
            "Businesses",
            "Products & Tasks",
            "Deliverables",
            "Approval Inbox",
            "Storefront & Orders",
            "Websites",
            "Finance & AI Costs",
            "Agent Runs",
            "Orchestrator",
        ],
    )
    return page


def _require_token() -> bool:
    if not st.session_state.get("owner_token", "").strip():
        st.info(
            "Paste your Owner Bearer Token in the sidebar to load your portfolio. "
            "For local development, run `python -m app.cli.dev_token --minutes 60` "
            "inside `solo-business-ai/backend`."
        )
        return False
    return True


def _page_portfolio(client: DashboardApiClient) -> None:
    st.header("Portfolio Overview")
    if not _require_token():
        return

    try:
        overview = client.get_portfolio_overview()
        stop = client.get_emergency_stop()
    except ApiClientError as exc:
        st.error(exc.detail)
        return

    # Emergency stop banner & control
    if stop["active"]:
        st.error(
            f"**GLOBAL EMERGENCY STOP IS ACTIVE** — {stop.get('reason') or 'No reason recorded'}"
        )
    else:
        st.success(
            f"**Global emergency stop is cleared** — Last change: {stop.get('reason') or 'N/A'}"
        )

    col_cap1, col_cap2, col_cap3 = st.columns(3)
    col_cap1.metric("Emergency Stop", "ACTIVE" if stop["active"] else "CLEARED")
    col_cap2.metric(
        "Agent Execution", "ENABLED" if stop["agent_execution_enabled"] else "DISABLED"
    )
    col_cap3.metric(
        "External Actions", "ENABLED" if stop["external_actions_enabled"] else "DISABLED"
    )

    with st.expander("Change Global Emergency Stop (audited)"):
        with st.form("emergency_stop_form"):
            reason = st.text_input(
                "Reason (optional)",
                placeholder="Optional note...",
            )
            c1, c2 = st.columns(2)
            activate_clicked = c1.form_submit_button("Activate Emergency Stop", type="primary")
            clear_clicked = c2.form_submit_button("Clear Emergency Stop")
            if activate_clicked:
                try:
                    client.activate_emergency_stop(reason.strip() or "Activated by owner")
                    st.success("Emergency stop activated.")
                    st.rerun()
                except ApiClientError as exc:
                    st.error(exc.detail)
            elif clear_clicked:
                try:
                    client.clear_emergency_stop(reason.strip() or "Cleared by owner")
                    st.success("Emergency stop cleared.")
                    st.rerun()
                except ApiClientError as exc:
                    st.error(exc.detail)

    st.divider()

    # Portfolio KPIs — actual financials strictly separated from estimated AI costs
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Total Businesses", overview["total_businesses"])
    by_status = overview["businesses_by_status"]
    m2.metric(
        "Active / Paused",
        f"{by_status.get('active', 0)} / {by_status.get('paused', 0)}",
    )
    actual = overview["portfolio_actual_financials"]
    m3.metric("Actual Net (by currency)", _format_currency_map(actual["net_by_currency"]))
    m4.metric(
        "Estimated AI Usage Cost (USD)",
        f"${overview['portfolio_estimated_ai_usage_cost_usd']}",
        help="Strictly separate from actual revenue and expenses.",
    )

    st.subheader("Businesses in Portfolio")
    businesses = overview["businesses"]
    if not businesses:
        st.info("No businesses yet. Open the **Businesses** tab to create your first business.")
        return

    table_rows = [
        {
            "Name": b["name"],
            "Slug": b["slug"],
            "Status": b["status"],
            "Currency": b["currency"],
            "Monthly Budget (USD)": b["monthly_budget_usd"] or "—",
            "Products": b["product_count"],
            "Open Tasks": b["open_task_count"],
            "Pending Approvals": b["pending_approval_count"],
            "Actual Revenue": _format_currency_map(b["actual_financials"]["revenue_by_currency"]),
            "Actual Expenses": _format_currency_map(b["actual_financials"]["expense_by_currency"]),
            "Est. AI Cost (USD)": f"${b['estimated_ai_usage_cost_usd']}",
        }
        for b in businesses
    ]
    st.dataframe(table_rows, use_container_width=True, hide_index=True)


def _page_businesses(client: DashboardApiClient) -> None:
    st.header("Businesses")
    if not _require_token():
        return

    with st.expander("Create New Business", expanded=False):
        with st.form("create_business_form"):
            name = st.text_input("Business name", placeholder="North Star Studio")
            slug = st.text_input("Slug (lowercase letters, numbers, hyphens)", placeholder="north-star")
            description = st.text_area("Description (optional)")
            c1, c2, c3 = st.columns(3)
            status_val = c1.selectbox("Initial status", ["draft", "active", "paused"])
            currency = c2.text_input("Currency (3-letter code)", value="GBP", max_chars=3)
            budget = c3.text_input("Monthly budget USD (optional, e.g. 250.00)", value="")
            if st.form_submit_button("Create Business", type="primary"):
                payload = {
                    "name": name,
                    "slug": slug,
                    "description": description or None,
                    "status": status_val,
                    "currency": currency.upper(),
                }
                if budget.strip():
                    payload["monthly_budget_usd"] = budget.strip()
                try:
                    client.create_business(payload)
                    st.success(f"Created business '{name}'.")
                    st.rerun()
                except ApiClientError as exc:
                    st.error(exc.detail)

    try:
        businesses = client.list_businesses()
    except ApiClientError as exc:
        st.error(exc.detail)
        return

    if not businesses:
        st.info("No businesses created yet.")
        return

    labels = {f"{b['name']} ({b['slug']}) — {b['status']}": b for b in businesses}
    chosen_label = st.selectbox("Select a business to manage", list(labels.keys()))
    biz = labels[chosen_label]

    st.write(
        f"**Status:** `{biz['status']}` · **Currency:** `{biz['currency']}` · "
        f"**Monthly Budget (USD):** `{biz['monthly_budget_usd'] or 'None'}`"
    )
    if biz.get("description"):
        st.write(biz["description"])

    with st.form("monthly_budget_form"):
        st.caption(
            "Monthly AI budget: caps this business's estimated AI usage per calendar month. "
            "When the remaining budget cannot cover the next task, its tasks wait while other "
            "businesses keep running. Leave empty for no per-business limit."
        )
        current = biz["monthly_budget_usd"]
        new_budget = st.text_input(
            "Monthly AI budget USD (e.g. 25.00)",
            value="" if current is None else str(current),
            key=f"budget_{biz['id']}",
        )
        if st.form_submit_button("Save monthly AI budget"):
            value = new_budget.strip() or None
            try:
                client.update_business(biz["id"], {"monthly_budget_usd": value})
                st.success("Monthly AI budget saved." if value else "Monthly AI budget removed.")
                st.rerun()
            except ApiClientError as exc:
                st.error(exc.detail)

    c_pause, c_archive = st.columns(2)
    with c_pause:
        with st.form("pause_resume_form"):
            reason = st.text_input("Reason (optional)", key="pause_reason")
            b1, b2 = st.columns(2)
            if b1.form_submit_button("Pause Business"):
                try:
                    client.pause_business(biz["id"], reason.strip() or "Paused by owner")
                    st.success("Business paused.")
                    st.rerun()
                except ApiClientError as exc:
                    st.error(exc.detail)
            if b2.form_submit_button("Resume Business"):
                try:
                    client.resume_business(biz["id"], reason.strip() or "Resumed by owner")
                    st.success("Business resumed.")
                    st.rerun()
                except ApiClientError as exc:
                    st.error(exc.detail)

    with c_archive:
        with st.form("archive_business_form"):
            st.caption("Archiving makes a business read-only while preserving all audit logs.")
            if st.form_submit_button("Archive Business"):
                try:
                    client.update_business(biz["id"], {"status": "archived"})
                    st.success("Business archived (audit history preserved).")
                    st.rerun()
                except ApiClientError as exc:
                    st.error(exc.detail)


def _select_business(client: DashboardApiClient, *, key: str | None = None) -> dict | None:
    try:
        businesses = client.list_businesses()
    except ApiClientError as exc:
        st.error(exc.detail)
        return None
    if not businesses:
        st.info("Create a business first under **Businesses**.")
        return None
    labels = {f"{b['name']} ({b['slug']}) [{b['status']}]": b for b in businesses}
    choice = st.selectbox("Business", list(labels.keys()), key=key)
    return labels[choice]


def _page_products_and_tasks(client: DashboardApiClient) -> None:
    st.header("Products & Tasks")
    if not _require_token():
        return

    biz = _select_business(client)
    if biz is None:
        return

    if biz["status"] in ("paused", "archived"):
        st.warning(
            f"This business is currently **{biz['status']}**. Creating new tasks is blocked until it is active."
        )

    tab_prod, tab_tasks = st.tabs(["Products", "Tasks"])

    with tab_prod:
        with st.form("create_product_form"):
            p_name = st.text_input("Product name")
            p_desc = st.text_area("Product description (optional)")
            c1, c2, c3 = st.columns(3)
            p_status = c1.selectbox("Status", ["idea", "draft", "active", "paused", "retired"])
            p_price = c2.text_input(
                "Unit price (optional — leave blank for Research Agent to recommend)",
                placeholder="Leave blank for fair-market research",
            )
            p_cur = c3.text_input("Currency", value=biz["currency"], max_chars=3)
            if st.form_submit_button("Add Product"):
                payload = {
                    "name": p_name,
                    "description": p_desc or None,
                    "status": p_status,
                    "currency": p_cur.upper(),
                }
                if p_price.strip():
                    payload["unit_price"] = p_price.strip()
                try:
                    client.create_product(biz["id"], payload)
                    st.success("Product created.")
                    st.rerun()
                except ApiClientError as exc:
                    st.error(exc.detail)

        try:
            products = client.list_products(biz["id"])
        except ApiClientError as exc:
            st.error(exc.detail)
            products = []

        if not products:
            st.info("No products for this business yet.")
        else:
            st.dataframe(
                [
                    {
                        "Name": p["name"],
                        "Status": p["status"],
                        "Unit Price": f"{p['currency']} {p['unit_price']}" if p["unit_price"] else "—",
                        "Created": p["created_at"],
                    }
                    for p in products
                ],
                use_container_width=True,
                hide_index=True,
            )

    with tab_tasks:
        presets = {
            "Custom task": ("", "research", ""),
            "Competitor & Fair-Market Price Research": (
                f"Research competitors and fair-market pricing for {biz['name']}",
                "research",
                f"Research real competitors, asking prices, buyer pain points, must-have features, and recommend a fair launch price for {biz['name']}.",
            ),
            "Build Product & Excel Workbook": (
                f"Design and generate downloadable Excel workbook for {biz['name']}",
                "product",
                "Draft the product specification, sales listing copy, fair-market price, and invoke the excel_job_manager deliverable generator to build the Blank and Worked-Example workbooks.",
            ),
            "Portfolio Review": (
                f"Weekly portfolio review for {biz['name']}",
                "portfolio_manager",
                "Review actual revenue, expenses, open tasks, and estimated AI spend, and recommend top 3 actions.",
            ),
        }
        preset_choice = st.selectbox("Quick-fill preset (less typing)", list(presets.keys()))
        p_title, p_type, p_desc = presets[preset_choice]

        with st.form("create_task_form"):
            t_title = st.text_input("Task title", value=p_title)
            t_type = st.text_input("Task type", value=p_type)
            t_desc = st.text_area("Description (optional)", value=p_desc)
            c1, c2 = st.columns(2)
            t_cost = c1.text_input("Cost limit USD (optional, e.g. 0.50)", value="0.50")
            t_turns = c2.number_input("Max turns", min_value=1, max_value=100, value=10)
            if st.form_submit_button("Queue Task"):
                payload = {
                    "title": t_title,
                    "task_type": t_type,
                    "description": t_desc or None,
                    "max_turns": int(t_turns),
                }
                if t_cost.strip():
                    payload["cost_limit_usd"] = t_cost.strip()
                try:
                    client.create_task(biz["id"], payload)
                    st.success("Task queued.")
                    st.rerun()
                except ApiClientError as exc:
                    st.error(exc.detail)

        try:
            tasks = client.list_tasks(biz["id"])
        except ApiClientError as exc:
            st.error(exc.detail)
            tasks = []

        if not tasks:
            st.info("No tasks queued for this business yet.")
        else:
            valid_roles = [
                "research",
                "product",
                "portfolio_manager",
                "marketing",
                "growth",
                "finance",
            ]
            for t in tasks:
                with st.container(border=True):
                    c1, c2, c3, c4 = st.columns([4, 1.5, 1.4, 1])
                    c1.write(
                        f"**{t['title']}** (`{t['task_type']}`) — status: `{t['status']}` · "
                        f"limit: `${t['cost_limit_usd'] or 'default'}` · max turns: `{t['max_turns']}`"
                    )
                    if t["status"] == "queued":
                        default_idx = (
                            valid_roles.index(t["task_type"])
                            if t["task_type"] in valid_roles
                            else 0
                        )
                        role_choice = c2.selectbox(
                            "Role",
                            valid_roles,
                            index=default_idx,
                            key=f"role_{t['id']}",
                            label_visibility="collapsed",
                        )
                        auto_ho = False
                        if role_choice == "research":
                            auto_ho = st.checkbox(
                                "Auto-handover to Product Agent & generate deliverables",
                                value=True,
                                key=f"autoho_{t['id']}",
                            )
                        if c3.button("Run Task", key=f"run_{t['id']}", type="primary"):
                            try:
                                run_res = client.run_task(
                                    biz["id"],
                                    t["id"],
                                    agent_role=role_choice,
                                    auto_handover=auto_ho,
                                )
                                st.success(
                                    f"Run finished ({run_res['status']}, provider={run_res['provider']}, "
                                    f"est. cost=${run_res['total_estimated_cost_usd']}). "
                                    "Check Agent Runs, Deliverables, and Approval Inbox."
                                )
                                st.rerun()
                            except ApiClientError as exc:
                                st.warning(f"Run blocked: {exc.detail}")
                        if c4.button("Cancel", key=f"cancel_{t['id']}"):
                            try:
                                client.cancel_task(biz["id"], t["id"])
                                st.rerun()
                            except ApiClientError as exc:
                                st.error(exc.detail)


def _page_approvals(client: DashboardApiClient) -> None:
    st.header("Approval Inbox")
    if not _require_token():
        return

    status_filter = st.selectbox("Filter by status", ["all", "pending", "approved", "rejected"])
    try:
        approvals = client.list_approvals(
            status=None if status_filter == "all" else status_filter
        )
    except ApiClientError as exc:
        st.error(exc.detail)
        return

    if not approvals:
        st.info("Approval inbox is empty.")
        return

    for appr in approvals:
        with st.container(border=True):
            st.write(
                f"**{appr['action_type']}** — `{appr['status']}` · "
                f"execution: `{appr['execution_status']}` · requested by `{appr['requested_by']}`"
            )
            st.write(appr["summary"])
            result = appr.get("execution_result") or {}
            if appr["execution_status"] == "failed" and result.get("error"):
                st.error(f"Execution failed (safe to retry): {result['error']}")
            if appr["action_type"] == "publish_listing" and result.get("url"):
                st.success(f"Live: {result['url']}")
            if appr["status"] == "pending":
                reason = st.text_input(
                    "Reason (optional)", key=f"reason_{appr['id']}"
                )
                c1, c2 = st.columns(2)
                if c1.button("Approve", key=f"approve_{appr['id']}", type="primary"):
                    try:
                        res = client.approve_approval(appr["id"], reason.strip() or "Approved")
                        if res.get("execution_status") == "executed":
                            st.success("Approved and executed.")
                        else:
                            st.success("Approved.")
                        st.rerun()
                    except ApiClientError as exc:
                        st.error(exc.detail)
                if c2.button("Reject", key=f"reject_{appr['id']}"):
                    try:
                        client.reject_approval(appr["id"], reason.strip() or "Rejected")
                        st.success("Rejected.")
                        st.rerun()
                    except ApiClientError as exc:
                        st.error(exc.detail)
            elif appr["status"] == "approved" and appr["execution_status"] != "executed":
                label = "Retry" if appr["execution_status"] == "failed" else "Attempt Execute"
                if st.button(label, key=f"exec_{appr['id']}"):
                    try:
                        res = client.execute_approval(appr["id"])
                        st.success(f"Executed (already_executed={res['already_executed']}).")
                        st.rerun()
                    except ApiClientError as exc:
                        st.warning(f"Execution blocked: {exc.detail}")


_SEVERITY_ICON = {"critical": "error", "warning": "warning", "info": "info"}


def _render_finance_report(client: DashboardApiClient) -> None:
    st.caption(
        "Computed exactly from your ledger by the Finance Agent (no AI model). Actual money and "
        "estimated AI usage are shown separately."
    )
    biz = _select_business(client, key="finance_report_biz")
    if biz is None:
        return
    month = st.text_input("Month (YYYY-MM, blank = current month)", key="finance_report_month").strip()
    try:
        report = client.get_finance_report(biz["id"], month=month or None)
    except ApiClientError as exc:
        st.error(exc.detail)
        return

    for alert in report["alerts"]:
        getattr(st, _SEVERITY_ICON.get(alert["severity"], "info"))(alert["message"])
    if not report["alerts"]:
        st.success("No finance alerts for this period.")

    st.subheader(f"Actual profit & loss — {report['period']['month']}")
    period = report["actual"]["period_by_currency"]
    if not period:
        st.info("No actual revenue or expenses recorded for this period.")
    else:
        st.dataframe(
            [
                {
                    "Currency": r["currency"],
                    "Revenue": r["revenue"],
                    "Expenses": r["expenses"],
                    "Net": r["net"],
                    "Net margin %": r["net_margin_pct"] if r["net_margin_pct"] is not None else "n/a",
                    "Expenses by category": ", ".join(
                        f"{k}: {v}" for k, v in r["expenses_by_category"].items()
                    ),
                }
                for r in period
            ],
            use_container_width=True,
            hide_index=True,
        )

    ai = report["estimated_ai_usage"]
    c1, c2, c3 = st.columns(3)
    c1.metric("Est. AI usage this period (USD)", f"${ai['period_usd']}")
    c2.metric(
        "Monthly AI budget used",
        f"{ai['monthly_budget_used_pct']}%" if ai["monthly_budget_used_pct"] is not None else "No budget set",
    )
    ratio = report["ai_spend_to_revenue"]["period"]
    c3.metric("AI spend / revenue", f"{ratio['ratio_pct']}%" if ratio["available"] else "n/a")
    if not ratio["available"] and ratio.get("reason"):
        st.caption(ratio["reason"])

    try:
        csv_bytes = client.download_accounting_csv(biz["id"], month=month or None)
        st.download_button(
            "Download accounting CSV (actual entries only)",
            data=csv_bytes,
            file_name=f"{biz['slug']}_accounting_{month or 'all'}.csv",
            mime="text/csv",
        )
    except ApiClientError as exc:
        st.error(exc.detail)

    st.markdown("**Agent reviews** — queued tasks run through the orchestrator like any other task.")
    b1, b2 = st.columns(2)
    if b1.button("Queue Finance review (free, deterministic)"):
        _queue_review_task(client, biz, "finance", "Monthly finance review")
    if b2.button("Queue Growth review (uses AI budget)"):
        _queue_review_task(client, biz, "growth", "Growth review: improvements, bundles, research")


def _queue_review_task(client: DashboardApiClient, biz: dict, role: str, title: str) -> None:
    try:
        client.create_task(
            biz["id"], {"title": title, "task_type": role, "assigned_agent": role}
        )
        st.success(f"Queued {role} task. Run the orchestrator tick or let the worker pick it up.")
    except ApiClientError as exc:
        st.error(exc.detail)


def _page_finance(client: DashboardApiClient) -> None:
    st.header("Actual Finance Ledger & Estimated AI Usage")
    st.caption(
        "Actual revenue and expenses are stored separately from estimated AI model usage costs."
    )
    if not _require_token():
        return

    tab_report, tab_actual, tab_ai = st.tabs(
        ["Finance Report", "Actual Finance Ledger", "Estimated AI Usage Costs"]
    )

    with tab_report:
        _render_finance_report(client)

    with tab_actual:
        biz = _select_business(client)
        if biz is not None:
            try:
                summary = client.get_finance_summary(biz["id"])
                entries = client.list_financial_entries(biz["id"])
            except ApiClientError as exc:
                st.error(exc.detail)
                return

            c1, c2, c3 = st.columns(3)
            c1.metric("Actual Revenue", _format_currency_map(summary["revenue_by_currency"]))
            c2.metric("Actual Expenses", _format_currency_map(summary["expense_by_currency"]))
            c3.metric("Actual Net", _format_currency_map(summary["net_by_currency"]))

            with st.expander("Record Actual Revenue or Expense"):
                with st.form("record_finance_form"):
                    f1, f2, f3 = st.columns(3)
                    e_type = f1.selectbox("Type", ["revenue", "expense"])
                    amount = f2.text_input("Amount (exact decimal, e.g. 49.99)")
                    currency = f3.text_input("Currency", value=biz["currency"], max_chars=3)
                    category = st.text_input("Category", placeholder="sales, hosting, fees...")
                    desc = st.text_input("Description (optional)")
                    if st.form_submit_button("Record Entry", type="primary"):
                        try:
                            client.record_financial_entry(
                                biz["id"],
                                {
                                    "entry_type": e_type,
                                    "amount": amount.strip(),
                                    "currency": currency.upper(),
                                    "category": category,
                                    "description": desc or None,
                                    "occurred_at": datetime.now(timezone.utc).isoformat(),
                                },
                            )
                            st.success("Financial entry recorded.")
                            st.rerun()
                        except ApiClientError as exc:
                            st.error(exc.detail)

            if not entries:
                st.info("No actual financial entries recorded for this business yet.")
            else:
                st.dataframe(
                    [
                        {
                            "Date": e["occurred_at"],
                            "Type": e["entry_type"],
                            "Amount": f"{e['currency']} {e['amount']}",
                            "Category": e["category"],
                            "Description": e["description"] or "",
                        }
                        for e in entries
                    ],
                    use_container_width=True,
                    hide_index=True,
                )

    with tab_ai:
        try:
            portfolio_ai = client.get_portfolio_ai_usage_rollup()
        except ApiClientError as exc:
            st.error(exc.detail)
            return

        c1, c2, c3 = st.columns(3)
        c1.metric("Portfolio Est. AI Cost (USD)", f"${portfolio_ai['total_estimated_cost_usd']}")
        c2.metric("Total Input Tokens", portfolio_ai["total_input_tokens"])
        c3.metric("Total Output Tokens", portfolio_ai["total_output_tokens"])

        if not portfolio_ai["by_model"]:
            st.info("No estimated AI usage recorded yet.")
        else:
            st.dataframe(portfolio_ai["by_model"], use_container_width=True, hide_index=True)


def _page_agent_runs(client: DashboardApiClient) -> None:
    st.header("Agent Runs")
    if not _require_token():
        return

    try:
        runs = client.list_portfolio_agent_runs()
    except ApiClientError as exc:
        st.error(exc.detail)
        return

    if not runs:
        st.info(
            "No agent runs recorded yet. Agent execution defaults to disabled until enabled "
            "and a live model is configured."
        )
        return

    st.dataframe(
        [
            {
                "Started": r["started_at"],
                "Role": r["agent_role"],
                "Provider": r["provider"],
                "Model": r["model"],
                "Status": r["status"],
                "Turns": r["turns_used"],
                "Est. Cost (USD)": f"${r['total_estimated_cost_usd']}",
            }
            for r in runs
        ],
        use_container_width=True,
        hide_index=True,
    )

    st.subheader("Full Agent Outputs")
    for r in runs:
        label = (
            f"{r['agent_role']} · {r['status']} · {r['provider']}/{r['model']} "
            f"(${r['total_estimated_cost_usd']})"
        )
        with st.expander(label):
            if r["error_message"]:
                st.error(r["error_message"])
            if r["output_summary"]:
                st.markdown(r["output_summary"])
            else:
                st.caption("No output text recorded for this run.")
            if r["agent_role"] == "research" and r["status"] == "completed":
                if st.button(
                    "One-Click Handover to Product Agent",
                    key=f"ho_{r['id']}",
                    type="primary",
                ):
                    try:
                        prod_run = client.handover_research_to_product(
                            r["business_id"], r["task_id"]
                        )
                        st.success(
                            f"Product Agent finished ({prod_run['status']}). "
                            "Check Deliverables and Approval Inbox!"
                        )
                        st.rerun()
                    except ApiClientError as exc:
                        st.warning(f"Handover blocked: {exc.detail}")


def _page_deliverables(client: DashboardApiClient) -> None:
    st.header("Deliverables")
    st.caption(
        "Generated product files (versioned, business-isolated, and automatically QA-checked)."
    )
    if not _require_token():
        return

    biz = _select_business(client)
    if biz is None:
        return

    try:
        generators = client.list_deliverable_generators()
        items = client.list_deliverables(biz["id"])
    except ApiClientError as exc:
        st.error(exc.detail)
        return

    with st.expander("Manual Generate Deliverable (optional — Product Agent also triggers this automatically)"):
        gen_map = {f"{g['label']} ({g['key']})": g for g in generators}
        with st.form("manual_deliverable_form"):
            chosen_gen = st.selectbox("Generator", list(gen_map.keys()))
            d_title = st.text_input("Deliverable title", value="Small Business Job Manager")
            ctx_text = st.text_area(
                "Generator context (JSON, optional)",
                value="{}",
                help=(
                    "PDF guides need 'sections', spreadsheets need 'sheets', landing pages use "
                    "'headline', 'benefits', 'features', 'faq'. See the README for the full shape."
                ),
            )
            if st.form_submit_button("Generate Files", type="primary"):
                try:
                    extra = json.loads(ctx_text or "{}")
                    if not isinstance(extra, dict):
                        raise ValueError("Context must be a JSON object.")
                except ValueError as exc:
                    st.error(f"Invalid context JSON: {exc}")
                    return
                try:
                    client.generate_deliverables(
                        biz["id"],
                        generator_key=gen_map[chosen_gen]["key"],
                        title=d_title,
                        context={"currency": biz["currency"], **extra},
                    )
                    st.success("Deliverable files generated and validated.")
                    st.rerun()
                except ApiClientError as exc:
                    st.error(exc.detail)

    if not items:
        st.info(
            "No deliverables generated for this business yet. Run a Research task with "
            "Auto-Handover or run the Product Agent to generate files automatically."
        )
        return

    for d in items:
        with st.container(border=True):
            c1, c2 = st.columns([4, 1.5])
            qa_badge = "PASSED" if d["validation_status"] == "passed" else "FAILED"
            c1.write(
                f"**{d['title']}** (`{d['file_name']}`) · v{d['version']} · "
                f"QA: `{qa_badge}` · Approval: `{d['approval_status']}` · "
                f"{d['file_size_bytes']} bytes"
            )
            try:
                file_bytes = client.download_deliverable_bytes(biz["id"], d["id"])
                if d["mime_type"] == "image/png":
                    c1.image(file_bytes, caption=d["file_name"], width=360)
                c2.download_button(
                    label="Download",
                    data=file_bytes,
                    file_name=d["file_name"],
                    mime=d["mime_type"],
                    key=f"dl_{d['id']}",
                    type="primary",
                )
            except ApiClientError as exc:
                c2.error(exc.detail)

            with st.expander("QA Validation Report & Manual Checks"):
                report = d.get("validation_report") or {}
                for chk in report.get("checks") or []:
                    prefix = "PASS" if chk.get("passed") else "FAIL"
                    st.write(f"- **[{prefix}]** `{chk.get('name')}`: {chk.get('detail')}")
                manual = report.get("manual_checks_required") or []
                if manual:
                    st.caption("Checks that cannot be performed automatically:")
                    for m in manual:
                        st.write(f"  - {m}")


def _page_orchestrator(client: DashboardApiClient) -> None:
    st.header("Orchestrator")
    st.caption(
        "Research → Portfolio Manager (evaluates, ranks, assigns) → Product → Marketing → "
        "Approval Inbox. The background worker (`python -m app.agents.worker`) runs these "
        "steps automatically; you can also run one step here."
    )
    if not _require_token():
        return

    try:
        status = client.get_orchestrator_status()
    except ApiClientError as exc:
        st.error(exc.detail)
        return

    daily_help = (
        f"Daily cap ${status['daily_limit_usd']} · remaining ${status['daily_remaining_usd']}"
        if float(status["daily_limit_usd"]) > 0
        else f"No daily cap (monthly remaining ${status['monthly_remaining_usd']})"
    )
    c1, c2, c3 = st.columns(3)
    c1.metric(
        "Estimated AI spend today (USD)",
        f"${status['spent_today_usd']}",
        help=daily_help,
    )
    c2.metric(
        "Estimated AI spend this month (USD)",
        f"${status['spent_month_usd']}",
        help=f"Monthly cap ${status['monthly_limit_usd']} · remaining ${status['monthly_remaining_usd']}",
    )
    c3.metric("Runnable tasks", len(status["runnable_tasks"]))
    st.write(
        f"Provider: `{status['agent_provider']}` · Agent execution enabled: "
        f"`{status['agent_execution_enabled']}` · Standing auto-handover: "
        f"`{status['standing_auto_handover_enabled']}` · Max workflow depth: "
        f"`{status['max_workflow_depth']}` · Max agent tasks/business/day: "
        f"`{status['max_agent_tasks_per_business_per_day']}`"
    )
    st.caption(
        "Estimated AI usage only — never mixed with actual revenue/expenses. "
        "External publishing and spending always wait in the Approval Inbox."
    )

    st.subheader("Per-business monthly AI budgets")
    st.caption(
        "Each business can set its own monthly AI budget (Businesses page). When a "
        "business's estimated AI usage this month leaves too little budget for its next "
        "task, its tasks wait while other businesses keep running."
    )
    budgets = status.get("business_budgets") or []
    if not budgets:
        st.info("No businesses yet.")
    else:
        st.dataframe(
            [
                {
                    "business": b["business_name"],
                    "status": b["business_status"],
                    "monthly budget (USD)": (
                        f"${b['monthly_budget_usd']}" if b["monthly_budget_usd"] is not None else "No limit"
                    ),
                    "estimated AI spend this month (USD)": f"${b['spent_month_usd']}",
                    "remaining (USD)": (
                        f"${b['monthly_remaining_usd']}" if b["monthly_remaining_usd"] is not None else "—"
                    ),
                    "budget reached": "Yes" if b["budget_reached"] else "No",
                }
                for b in budgets
            ],
            use_container_width=True,
        )
        reached = [b["business_name"] for b in budgets if b["budget_reached"]]
        if reached:
            st.warning("Monthly AI budget used up: " + ", ".join(reached))

    if st.button("Run one orchestrator step", type="primary"):
        try:
            res = client.run_orchestrator_tick()
            msg = f"{res['status']}: {res['message']}"
            if res["status"] == "ran":
                st.success(msg)
            else:
                st.info(msg)
            if res.get("approval_id"):
                st.warning("The Portfolio Manager's plan is waiting in the Approval Inbox.")
        except ApiClientError as exc:
            st.warning(exc.detail)

    st.subheader("Runnable queue (priority order)")
    if not status["runnable_tasks"]:
        st.info("No runnable tasks. Queue a Research task under Products & Tasks to start.")
    else:
        st.dataframe(
            [
                {
                    "title": t["title"],
                    "agent": t["agent_role"],
                    "priority": t["priority"],
                    "depth": t["workflow_depth"],
                    "business_id": t["business_id"],
                }
                for t in status["runnable_tasks"]
            ],
            use_container_width=True,
        )

    st.subheader("Business memory")
    biz = _select_business(client)
    if biz is None:
        return
    try:
        memory = client.list_business_memory(biz["id"])
    except ApiClientError as exc:
        st.error(exc.detail)
        return
    if not memory:
        st.info("No memory recorded for this business yet.")
    for m in memory:
        with st.expander(f"[{m['category']}] {m['title']} — {m['source_agent_role']} · {m['created_at'][:16]}"):
            st.text(m["content"])


def main() -> None:
    page = _render_sidebar()
    client = _get_client()

    if page == "AI Command Centre":
        if _require_token():
            page_command_centre(client)
    elif page == "Portfolio Overview":
        _page_portfolio(client)
    elif page == "Businesses":
        _page_businesses(client)
    elif page == "Products & Tasks":
        _page_products_and_tasks(client)
    elif page == "Deliverables":
        _page_deliverables(client)
    elif page == "Approval Inbox":
        _page_approvals(client)
    elif page == "Storefront & Orders":
        if _require_token():
            biz = _select_business(client, key="storefront_biz")
            if biz is not None:
                page_storefront(client, biz)
    elif page == "Websites":
        if _require_token():
            biz = _select_business(client, key="websites_biz")
            if biz is not None:
                page_websites(client, biz)
    elif page == "Finance & AI Costs":
        _page_finance(client)
    elif page == "Agent Runs":
        _page_agent_runs(client)
    elif page == "Orchestrator":
        _page_orchestrator(client)


if __name__ == "__main__":
    main()
