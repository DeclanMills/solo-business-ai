"""HTTP client used by the Streamlit dashboard to talk to the FastAPI backend.

The dashboard NEVER connects directly to the database and NEVER holds
Supabase service-role keys. Every request goes through the backend API with
the owner's Bearer token.
"""

from dataclasses import dataclass
from typing import Any

import httpx


def supabase_sign_in(
    supabase_url: str,
    anon_key: str,
    email: str,
    password: str,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Email/password sign-in against Supabase Auth; returns the session JSON.

    Only the public anon key is used. The returned ``access_token`` is the
    owner JWT the backend verifies.
    """
    url = f"{supabase_url.rstrip('/')}/auth/v1/token?grant_type=password"
    try:
        with httpx.Client(timeout=15.0, transport=transport) as client:
            response = client.post(
                url,
                headers={"apikey": anon_key, "Content-Type": "application/json"},
                json={"email": email, "password": password},
            )
    except httpx.HTTPError as exc:
        raise ApiClientError(0, f"Could not reach Supabase: {exc.__class__.__name__}") from exc
    if response.status_code >= 400:
        try:
            body = response.json()
            detail = body.get("error_description") or body.get("msg") or body.get("message") or "Sign-in failed"
        except Exception:
            detail = "Sign-in failed"
        raise ApiClientError(response.status_code, str(detail))
    data = response.json()
    if not data.get("access_token"):
        raise ApiClientError(502, "Supabase did not return an access token")
    return data


class ApiClientError(RuntimeError):
    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"HTTP {status_code}: {detail}")


@dataclass
class DashboardApiClient:
    base_url: str
    token: str | None = None
    timeout: float = 15.0
    transport: httpx.BaseTransport | None = None

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token.strip()}"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.base_url.rstrip('/')}{path}"
        cleaned_params = (
            {k: v for k, v in params.items() if v is not None and v != ""}
            if params
            else None
        )
        try:
            with httpx.Client(
                timeout=self.timeout, transport=self.transport
            ) as client:
                response = client.request(
                    method,
                    url,
                    headers=self._headers(),
                    params=cleaned_params,
                    json=json_body,
                )
        except httpx.HTTPError as exc:
            raise ApiClientError(0, f"Could not reach API at {self.base_url}: {exc}") from exc

        if response.status_code >= 400:
            try:
                body = response.json()
                detail = body.get("detail", str(body))
            except Exception:
                detail = response.text or response.reason_phrase
            raise ApiClientError(response.status_code, str(detail))
        return response.json()

    # --- Health & System ----------------------------------------------------

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/health")

    def get_emergency_stop(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/system/emergency-stop")

    def activate_emergency_stop(self, reason: str) -> dict[str, Any]:
        return self._request(
            "POST", "/api/v1/system/emergency-stop/activate", json_body={"reason": reason}
        )

    def clear_emergency_stop(self, reason: str) -> dict[str, Any]:
        return self._request(
            "POST", "/api/v1/system/emergency-stop/clear", json_body={"reason": reason}
        )

    # --- Portfolio & Businesses ---------------------------------------------

    def get_portfolio_overview(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/portfolio/overview")

    def list_businesses(self, *, status: str | None = None) -> list[dict[str, Any]]:
        return self._request("GET", "/api/v1/businesses", params={"status": status})

    def create_business(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/v1/businesses", json_body=payload)

    def update_business(self, business_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", f"/api/v1/businesses/{business_id}", json_body=payload)

    def pause_business(self, business_id: str, reason: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/businesses/{business_id}/pause", json_body={"reason": reason}
        )

    def resume_business(self, business_id: str, reason: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/businesses/{business_id}/resume", json_body={"reason": reason}
        )

    # --- Products & Tasks ---------------------------------------------------

    def list_products(self, business_id: str, *, status: str | None = None) -> list[dict[str, Any]]:
        return self._request(
            "GET", f"/api/v1/businesses/{business_id}/products", params={"status": status}
        )

    def create_product(self, business_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/businesses/{business_id}/products", json_body=payload
        )

    def list_tasks(self, business_id: str, *, status: str | None = None) -> list[dict[str, Any]]:
        return self._request(
            "GET", f"/api/v1/businesses/{business_id}/tasks", params={"status": status}
        )

    def create_task(self, business_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/businesses/{business_id}/tasks", json_body=payload)

    def cancel_task(self, business_id: str, task_id: str) -> dict[str, Any]:
        return self._request(
            "PATCH",
            f"/api/v1/businesses/{business_id}/tasks/{task_id}",
            json_body={"status": "cancelled"},
        )

    # --- Approvals ----------------------------------------------------------

    def list_approvals(
        self, *, status: str | None = None, business_id: str | None = None
    ) -> list[dict[str, Any]]:
        return self._request(
            "GET",
            "/api/v1/approvals",
            params={"status": status, "business_id": business_id},
        )

    def request_approval(self, business_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/businesses/{business_id}/approvals", json_body=payload
        )

    def approve_approval(self, approval_id: str, reason: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/approvals/{approval_id}/approve", json_body={"reason": reason}
        )

    def reject_approval(self, approval_id: str, reason: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/approvals/{approval_id}/reject", json_body={"reason": reason}
        )

    def execute_approval(self, approval_id: str) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/approvals/{approval_id}/execute")

    # --- Finance Ledger & AI Usage ------------------------------------------

    def list_financial_entries(
        self, business_id: str, *, entry_type: str | None = None, currency: str | None = None
    ) -> list[dict[str, Any]]:
        return self._request(
            "GET",
            f"/api/v1/businesses/{business_id}/finance/entries",
            params={"entry_type": entry_type, "currency": currency},
        )

    def record_financial_entry(self, business_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/businesses/{business_id}/finance/entries", json_body=payload
        )

    def get_finance_summary(self, business_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/businesses/{business_id}/finance/summary")

    def get_finance_report(self, business_id: str, *, month: str | None = None) -> dict[str, Any]:
        return self._request(
            "GET", f"/api/v1/businesses/{business_id}/finance/report", params={"month": month}
        )

    def get_portfolio_finance_report(self, *, month: str | None = None) -> dict[str, Any]:
        return self._request("GET", "/api/v1/portfolio/finance/report", params={"month": month})

    def download_accounting_csv(self, business_id: str, *, month: str | None = None) -> bytes:
        url = f"{self.base_url.rstrip('/')}/api/v1/businesses/{business_id}/finance/export.csv"
        params = {"month": month} if month else None
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
                response = client.get(url, headers=self._headers(), params=params)
        except httpx.HTTPError as exc:
            raise ApiClientError(0, f"Download failed: {exc}") from exc
        if response.status_code >= 400:
            raise ApiClientError(response.status_code, response.text or "Download failed")
        return response.content

    def get_business_ai_usage_rollup(self, business_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/businesses/{business_id}/ai-usage/rollup")

    def get_portfolio_ai_usage_rollup(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/portfolio/ai-usage/rollup")

    # --- Agent Runs ---------------------------------------------------------

    def list_portfolio_agent_runs(
        self, *, business_id: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        return self._request(
            "GET",
            "/api/v1/portfolio/agent-runs",
            params={"business_id": business_id, "status": status},
        )

    def run_task(
        self,
        business_id: str,
        task_id: str,
        *,
        agent_role: str = "research",
        auto_handover: bool = False,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/businesses/{business_id}/tasks/{task_id}/run",
            json_body={"agent_role": agent_role, "auto_handover": auto_handover},
        )

    def handover_research_to_product(
        self, business_id: str, task_id: str
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/businesses/{business_id}/tasks/{task_id}/handover-to-product",
        )

    # --- Deliverables -------------------------------------------------------

    def list_deliverable_generators(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/v1/deliverables/generators")

    def list_deliverables(self, business_id: str) -> list[dict[str, Any]]:
        return self._request("GET", f"/api/v1/businesses/{business_id}/deliverables")

    def generate_deliverables(
        self, business_id: str, *, generator_key: str, title: str, context: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return self._request(
            "POST",
            f"/api/v1/businesses/{business_id}/deliverables/generate",
            json_body={
                "generator_key": generator_key,
                "title": title,
                "context": context or {},
            },
        )

    # --- Orchestrator & memory (Milestone 8) ---------------------------------

    def get_agents_overview(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/agents/overview")

    def get_orchestrator_status(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/orchestrator/status")

    def run_orchestrator_tick(self, business_id: str | None = None) -> dict[str, Any]:
        body = {"business_id": business_id} if business_id else {}
        return self._request("POST", "/api/v1/orchestrator/tick", json_body=body)

    def list_business_memory(self, business_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        return self._request(
            "GET", f"/api/v1/businesses/{business_id}/memory", params={"limit": limit}
        )

    def download_deliverable_bytes(self, business_id: str, deliverable_id: str) -> bytes:
        url = f"{self.base_url.rstrip('/')}/api/v1/businesses/{business_id}/deliverables/{deliverable_id}/download"
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
                response = client.get(url, headers=self._headers())
        except httpx.HTTPError as exc:
            raise ApiClientError(0, f"Download failed: {exc}") from exc
        if response.status_code >= 400:
            raise ApiClientError(response.status_code, response.text or "Download failed")
        return response.content

    # --- Storefront (Milestone 10) ------------------------------------------

    def list_listings(self, business_id: str) -> list[dict[str, Any]]:
        return self._request("GET", f"/api/v1/businesses/{business_id}/storefront/listings")

    def propose_listing(self, business_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/businesses/{business_id}/storefront/listings/propose", json_body=payload
        )

    def propose_unpublish(self, business_id: str, listing_id: str, reason: str | None = None) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/businesses/{business_id}/storefront/listings/{listing_id}/unpublish",
            json_body={"reason": reason or None},
        )

    def list_orders(self, business_id: str) -> list[dict[str, Any]]:
        return self._request("GET", f"/api/v1/businesses/{business_id}/storefront/orders")

    def retry_delivery(self, business_id: str, order_id: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/businesses/{business_id}/storefront/orders/{order_id}/deliver"
        )

    # --- Business websites & custom domains (Milestone 11) ----------------

    def website_overview(self, business_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/businesses/{business_id}/website")

    def website_preview(self, business_id: str, version_id: str, page: str = "home") -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/v1/businesses/{business_id}/website/versions/{version_id}/preview",
            params={"page": page},
        )

    def request_website_redesign(self, business_id: str, notes: str | None = None) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/businesses/{business_id}/website/redesign", json_body={"notes": notes or None}
        )

    def propose_website_version(self, business_id: str, version_id: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/businesses/{business_id}/website/versions/{version_id}/propose"
        )

    def add_domain(self, business_id: str, hostname: str, make_primary: bool = True) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/businesses/{business_id}/website/domains",
            json_body={"hostname": hostname, "make_primary": make_primary},
        )

    def domain_dns(self, business_id: str, domain_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/businesses/{business_id}/website/domains/{domain_id}/dns")

    def check_domain(self, business_id: str, domain_id: str) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/businesses/{business_id}/website/domains/{domain_id}/check")

    def remove_domain(self, business_id: str, domain_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/v1/businesses/{business_id}/website/domains/{domain_id}")
