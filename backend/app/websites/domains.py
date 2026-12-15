"""Custom-domain validation, DNS instructions and the read-only status check.

The status check never changes DNS or provider settings. It resolves the
hostname (DNS) and requests ``https://<host>/robots.txt`` (valid TLS + the app
answering for that host). Both probes are injectable for tests.
"""

import ipaddress
import re
import socket
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import Settings

_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
Resolver = Callable[[str], list[str]]


class DomainError(ValueError):
    pass


def _default_resolver(hostname: str) -> list[str]:
    infos = socket.getaddrinfo(hostname, 443, proto=socket.IPPROTO_TCP)
    return sorted({info[4][0] for info in infos})


def shared_host(settings: Settings) -> str | None:
    if not settings.public_base_url:
        return None
    return (urlparse(settings.public_base_url).hostname or "").lower() or None


def normalize_hostname(value: str, settings: Settings) -> str:
    host = (value or "").strip().lower()
    host = re.sub(r"^[a-z]+://", "", host).split("/")[0].split(":")[0].rstrip(".")
    if not host or len(host) > 253 or "." not in host:
        raise DomainError("Enter a full hostname such as shop.example.com.")
    try:
        ipaddress.ip_address(host)
        is_ip = True
    except ValueError:
        is_ip = False
    if is_ip:
        raise DomainError("Use a hostname, not an IP address.")
    labels = host.split(".")
    if not all(_LABEL.match(label) for label in labels) or labels[-1].isdigit():
        raise DomainError("Hostname contains invalid characters.")
    if host == "localhost" or host.endswith(".localhost") or host == shared_host(settings):
        raise DomainError("That hostname is reserved for the platform itself.")
    return host


def is_apex(hostname: str) -> bool:
    # Heuristic for common 2-label apex domains and well-known 2-part public suffixes.
    labels = hostname.split(".")
    two_part = {"co.uk", "org.uk", "com.au", "co.nz", "co.jp", "com.br"}
    if len(labels) == 2:
        return True
    return len(labels) == 3 and ".".join(labels[-2:]) in two_part


def dns_instructions(hostname: str, settings: Settings) -> dict[str, Any]:
    target = settings.site_cname_target or "<the CNAME target Railway shows for this domain>"
    records = [{"type": "CNAME", "name": hostname, "value": target}]
    notes = [
        "1. In Railway: API service -> Settings -> Networking -> Custom Domain -> add this hostname.",
        "2. At your DNS provider, create the record(s) below exactly as Railway shows them "
        "(including any TXT verification record Railway lists).",
        "3. Approve the 'attach domain' request in the Approval Inbox, then run the status check here. "
        "HTTPS certificates are issued by Railway automatically once DNS resolves (can take up to an hour).",
    ]
    if is_apex(hostname):
        notes.append(
            "This is an apex (root) domain: many DNS providers do not allow a CNAME at the root. Use the "
            "provider's ALIAS/ANAME/'CNAME flattening' record with the same target, or use a www subdomain."
        )
    return {"hostname": hostname, "records": records, "steps": notes}


def check_domain(hostname: str, *, resolver: Resolver | None = None,
                 transport: httpx.BaseTransport | None = None, timeout: float = 8.0) -> dict[str, Any]:
    """Read-only DNS + HTTPS probe. Returns a JSON-safe result incl. ``check_status``."""
    result: dict[str, Any] = {
        "hostname": hostname, "dns_ok": False, "addresses": [], "https_ok": False,
        "http_status": None, "detail": "", "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        addresses = (resolver or _default_resolver)(hostname)
    except (OSError, UnicodeError) as exc:
        addresses = []
        result["detail"] = f"DNS lookup failed ({exc.__class__.__name__})"
    result["addresses"] = list(addresses)[:8]
    result["dns_ok"] = bool(addresses)
    if not addresses:
        result["detail"] = result["detail"] or "DNS does not resolve yet"
        result["check_status"] = "failed"
        return result
    try:
        with httpx.Client(timeout=timeout, transport=transport, follow_redirects=False) as client:
            response = client.get(f"https://{hostname}/robots.txt")
        result["http_status"] = response.status_code
        result["https_ok"] = response.status_code == 200
        result["detail"] = (
            "HTTPS OK and the site answers" if result["https_ok"]
            else f"HTTPS reachable but returned HTTP {response.status_code} (is the domain attached and the site live?)"
        )
    except httpx.HTTPError as exc:
        result["detail"] = f"DNS OK; HTTPS not ready ({exc.__class__.__name__}: certificate pending or host not added in Railway)"
    result["check_status"] = "live" if result["https_ok"] else "dns_ok"
    return result
