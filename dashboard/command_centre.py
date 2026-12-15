"""AI Command Centre page: every agent in rank order with live monitoring stats.

Reads one read-only snapshot from ``GET /api/v1/agents/overview``. All numbers
come from real database rows; agents with no history show empty values.
"""

from datetime import datetime, timezone
from html import escape

import streamlit as st

from api_client import ApiClientError, DashboardApiClient

STATE_STYLE = {
    "working": ("WORKING", "#16a34a"),
    "awaiting_approval": ("AWAITING APPROVAL", "#d97706"),
    "queued": ("QUEUED", "#2563eb"),
    "idle": ("IDLE", "#64748b"),
    "stopped": ("STOPPED", "#dc2626"),
}

RUN_STATUS_COLOR = {
    "completed": "#16a34a",
    "awaiting_approval": "#d97706",
    "running": "#2563eb",
}

_CSS = """
<style>
.cc-card {border:1px solid rgba(148,163,184,.35); border-radius:10px; padding:14px 18px;
          margin-bottom:4px; background:rgba(148,163,184,.06);}
.cc-head {display:flex; align-items:center; gap:12px; flex-wrap:wrap;}
.cc-rank {font-family:ui-monospace,Menlo,Consolas,monospace; font-weight:700; font-size:1.05rem;
          background:#0f172a; color:#e2e8f0; border-radius:6px; padding:2px 9px;}
.cc-title {font-weight:700; font-size:1.1rem;}
.cc-pill {font-family:ui-monospace,Menlo,Consolas,monospace; font-size:.72rem; font-weight:700;
          color:#fff; border-radius:999px; padding:2px 10px; letter-spacing:.04em;}
.cc-chip {font-family:ui-monospace,Menlo,Consolas,monospace; font-size:.75rem;
          border:1px solid rgba(148,163,184,.5); border-radius:6px; padding:1px 7px; opacity:.85;}
.cc-sub {opacity:.75; font-size:.88rem; margin:4px 0 10px 0;}
.cc-grid {display:grid; grid-template-columns:repeat(8, minmax(0,1fr)); gap:8px;}
.cc-stat {border-left:3px solid rgba(148,163,184,.5); padding-left:8px;}
.cc-stat b {display:block; font-family:ui-monospace,Menlo,Consolas,monospace; font-size:1.02rem;}
.cc-stat span {font-size:.72rem; opacity:.7; text-transform:uppercase; letter-spacing:.04em;}
.cc-task {font-size:.85rem; margin-top:8px; font-family:ui-monospace,Menlo,Consolas,monospace;}
@media (max-width: 1100px) {.cc-grid {grid-template-columns:repeat(4, minmax(0,1fr));}}
</style>
"""


def _ago(iso: str | None, now: datetime) -> str:
    if not iso:
        return "never"
    seconds = int((now - datetime.fromisoformat(iso)).total_seconds())
    if seconds < 60:
        return f"{max(seconds, 0)}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def _fmt(value, suffix: str = "", none: str = "—") -> str:
    return none if value is None else f"{value}{suffix}"


def _usd(value: str) -> str:
    return f"${float(value):.4f}"


def _org_chart(agents: list[dict]) -> str:
    lines = [
        "digraph G {",
        'rankdir=TB; bgcolor="transparent"; nodesep=0.35; ranksep=0.6;',
        'node [shape=box, style="rounded,filled", fontname="Helvetica", fontsize=11, fontcolor="white", penwidth=0];',
        'edge [color="#94a3b8", arrowsize=0.6];',
    ]
    for a in agents:
        label, color = STATE_STYLE.get(a["state"], (a["state"].upper(), "#64748b"))
        lines.append(
            f'"{a["role"]}" [label="#{a["rank"]} {a["title"]}\\n{label} · q{a["queued_count"]}", '
            f'fillcolor="{color}"];'
        )
    for a in agents:
        if a["reports_to"]:
            lines.append(f'"{a["reports_to"]}" -> "{a["role"]}";')
    lines.append("}")
    return "\n".join(lines)


def _agent_card(a: dict, now: datetime) -> None:
    label, color = STATE_STYLE.get(a["state"], (a["state"].upper(), "#64748b"))
    last = a["last_run"]
    stats = [
        ("Active", a["active_count"]),
        ("Queued", a["queued_count"]),
        ("Awaiting OK", a["awaiting_approval_count"]),
        ("Runs 24h", a["runs_24h"]),
        ("Success 7d", _fmt(a["success_rate_7d_pct"], "%")),
        ("Failed 7d", a["failed_7d"]),
        ("Avg time", _fmt(a["avg_duration_seconds_7d"], "s")),
        ("Cost month", _usd(a["estimated_cost_month_usd"])),
    ]
    stat_html = "".join(
        f'<div class="cc-stat"><b>{escape(str(v))}</b><span>{escape(k)}</span></div>' for k, v in stats
    )
    tasks_html = "".join(
        f'<div class="cc-task">▸ [{escape(t["status"])}] {escape(t["title"])}'
        f' <span style="opacity:.6">· {escape(t["business_name"] or "")} · p{t["priority"]}</span></div>'
        for t in a["current_tasks"]
    )
    reports = "Top of chain · sole dispatcher" if not a["reports_to"] else "Reports to #1 Portfolio Manager"
    last_html = (
        f'Last run {escape(_ago(last["started_at"], now))} · '
        f'<span style="color:{RUN_STATUS_COLOR.get(last["status"], "#dc2626")}">{escape(last["status"])}</span>'
        if last
        else "No runs yet"
    )
    st.markdown(
        f"""<div class="cc-card">
<div class="cc-head">
  <span class="cc-rank">#{a["rank"]}</span>
  <span class="cc-title">{escape(a["title"])}</span>
  <span class="cc-pill" style="background:{color}">{label}</span>
  <span class="cc-chip">{escape(a["provider"])}:{escape(a["model"])}</span>
  <span class="cc-chip">{reports}</span>
</div>
<div class="cc-sub">{escape(a["responsibility"])} &nbsp;·&nbsp; {last_html}</div>
<div class="cc-grid">{stat_html}</div>
{tasks_html}
</div>""",
        unsafe_allow_html=True,
    )
    if last:
        with st.expander(f"#{a['rank']} {a['title']} — last output & telemetry"):
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Turns", last["turns_used"])
            c2.metric("Tokens in/out", f"{last['input_tokens']}/{last['output_tokens']}")
            c3.metric("Duration", _fmt(last["duration_seconds"], "s"))
            c4.metric("Est. cost", _usd(last["estimated_cost_usd"]))
            st.caption(
                f"Business: {last['business_name'] or '—'} · Task: {last['task_title'] or '—'} · "
                f"Run: {last['run_id']}"
            )
            if last["error_message"]:
                st.error(last["error_message"])
            st.code(last["summary"] or "(no output)", language=None, wrap_lines=True)


def _render(client: DashboardApiClient) -> None:
    try:
        data = client.get_agents_overview()
    except ApiClientError as exc:
        st.error(exc.detail)
        return
    now = datetime.now(timezone.utc)
    sysd = data["system"]
    agents = sorted(data["agents"], key=lambda a: a["rank"])

    if sysd["emergency_stop_active"]:
        st.error(f"EMERGENCY STOP ACTIVE — all agents halted. {sysd['emergency_stop_reason'] or ''}")
    elif not sysd["agent_execution_enabled"]:
        st.warning("AGENT_EXECUTION_ENABLED=false — agents cannot run tasks.")

    m = st.columns(6)
    m[0].metric("System", "STOPPED" if sysd["emergency_stop_active"] else "LIVE")
    m[1].metric("Provider", sysd["agent_provider"])
    m[2].metric("Open tasks", sysd["open_tasks"])
    m[3].metric("Pending approvals", sysd["pending_approvals"])
    m[4].metric("Businesses", f"{sysd['businesses_active']} active / {sysd['businesses_paused']} paused")
    m[5].metric("Last agent activity", _ago(sysd["last_agent_activity_at"], now))

    s1, s2 = st.columns(2)
    for col, label, spent, cap in (
        (s1, "Est. AI spend today", sysd["spent_today_usd"], sysd["daily_limit_usd"]),
        (s2, "Est. AI spend this month", sysd["spent_month_usd"], sysd["monthly_limit_usd"]),
    ):
        if float(cap) > 0:
            ratio = float(spent) / float(cap)
            col.progress(min(ratio, 1.0), text=f"{label}: {_usd(spent)} of ${float(cap):.2f} cap ({ratio * 100:.1f}%)")
        else:
            col.progress(0.0, text=f"{label}: {_usd(spent)} (no daily cap)")

    left, right = st.columns([1, 2.2])
    with left:
        st.subheader("Chain of command")
        st.graphviz_chart(_org_chart(agents), use_container_width=True)
        st.caption("Colour = live state · q = queued tasks. Only #1 assigns work.")
    with right:
        st.subheader("Agent leaderboard (by rank)")
        st.dataframe(
            [
                {
                    "Rank": a["rank"],
                    "Agent": a["title"],
                    "State": STATE_STYLE.get(a["state"], (a["state"],))[0],
                    "Queue": a["queued_count"],
                    "Runs 7d": a["runs_7d"],
                    "Success 7d %": float(a["success_rate_7d_pct"]) if a["success_rate_7d_pct"] else None,
                    "Failed 7d": a["failed_7d"],
                    "Avg s": a["avg_duration_seconds_7d"],
                    "Avg turns": a["avg_turns_7d"],
                    "Tokens 7d": a["input_tokens_7d"] + a["output_tokens_7d"],
                    "Cost today $": float(a["estimated_cost_today_usd"]),
                    "Cost month $": float(a["estimated_cost_month_usd"]),
                }
                for a in agents
            ],
            hide_index=True,
            use_container_width=True,
            column_config={
                "Success 7d %": st.column_config.ProgressColumn(
                    "Success 7d", min_value=0, max_value=100, format="%.0f%%"
                ),
                "Cost today $": st.column_config.NumberColumn(format="$%.4f"),
                "Cost month $": st.column_config.NumberColumn(format="$%.4f"),
            },
        )

    st.subheader("Agents")
    for a in agents:
        _agent_card(a, now)

    st.subheader("Recent activity")
    runs = data["recent_runs"]
    if not runs:
        st.info("No agent runs yet. Queue a task and run the worker or an orchestrator step.")
    else:
        rank_of = {a["role"]: a["rank"] for a in agents}
        title_of = {a["role"]: a["title"] for a in agents}
        st.dataframe(
            [
                {
                    "When": _ago(r["started_at"], now),
                    "Rank": rank_of.get(r["agent_role"]),
                    "Agent": title_of.get(r["agent_role"], r["agent_role"]),
                    "Business": r["business_name"],
                    "Task": r["task_title"],
                    "Status": r["status"],
                    "Turns": r["turns_used"],
                    "Secs": r["duration_seconds"],
                    "Cost $": float(r["estimated_cost_usd"]),
                    "Error": r["error_message"] or "",
                }
                for r in runs
            ],
            hide_index=True,
            use_container_width=True,
            column_config={"Cost $": st.column_config.NumberColumn(format="$%.4f")},
        )
    st.caption(f"Snapshot {data['generated_at']} · all figures from the database; AI costs are estimates.")


def page_command_centre(client: DashboardApiClient) -> None:
    st.markdown(_CSS, unsafe_allow_html=True)
    head, ctl1, ctl2 = st.columns([3, 1, 1])
    head.header("AI Command Centre")
    auto = ctl1.toggle("Auto-refresh", value=True)
    interval = ctl2.selectbox("Every", [5, 10, 30, 60], index=1, format_func=lambda s: f"{s}s")

    @st.fragment(run_every=interval if auto else None)
    def _live() -> None:
        _render(client)

    _live()
