"""Host-header routing for custom business domains (pure ASGI middleware).

* Requests whose ``Host`` is an ACTIVE custom domain (a ``host:`` row in
  ``website_routes``) are rewritten to ``/s/<business-slug><path>``. Every path
  on that host therefore resolves inside that one business's site: the owner
  API, webhooks and other businesses' sections are unreachable from it
  (``/api/v1/...`` becomes ``/s/<slug>/api/v1/...`` -> 404).
* The platform's own hosts (PUBLIC_BASE_URL host, localhost, testserver) are
  passed through untouched; so are unknown hosts, where only the shared
  routes exist (there is no catch-all, so unknown sites get a 404).
"""

from urllib.parse import urlparse

import anyio

from app.websites.service import slug_for_host

_PLATFORM_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "testserver", "0.0.0.0"})


def _host_from_scope(scope) -> str:
    for name, value in scope.get("headers") or []:
        if name == b"host":
            raw = value.decode("latin-1").strip().lower()
            if raw.startswith("["):  # IPv6 literal
                return raw.split("]")[0].lstrip("[")
            return raw.split(":")[0].rstrip(".")
    return ""


class HostRoutingMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    def _platform_hosts(self, scope) -> frozenset[str]:
        settings = scope["app"].state.settings
        shared = (urlparse(settings.public_base_url).hostname or "").lower() if settings.public_base_url else ""
        return _PLATFORM_HOSTS | ({shared} if shared else set())

    def _lookup(self, scope, host: str) -> str | None:
        session = scope["app"].state.session_factory()
        try:
            return slug_for_host(session, host)
        finally:
            session.close()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or "app" not in scope:
            await self.app(scope, receive, send)
            return
        host = _host_from_scope(scope)
        if not host or host in self._platform_hosts(scope) or "." not in host:
            await self.app(scope, receive, send)
            return
        slug = await anyio.to_thread.run_sync(self._lookup, scope, host)
        if slug is None:
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or "/"
        new_path = f"/s/{slug}{path}"
        scope = dict(scope)
        scope["path"] = new_path
        scope["raw_path"] = new_path.encode("utf-8")
        state = dict(scope.get("state") or {})
        state["site_host"] = host
        scope["state"] = state
        await self.app(scope, receive, send)
