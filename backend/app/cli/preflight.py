"""Go-live preflight: READ-ONLY checks of every external dependency.

Run before enabling external actions, locally and on Railway:

    python -m app.cli.preflight

Checks (nothing is created, charged, sent or uploaded):
  * configuration problems that would block EXTERNAL_ACTIONS_ENABLED
  * database reachable and migrated to the latest revision
  * PostgreSQL: the app role cannot bypass Row-Level Security
  * Stripe key valid (GET /v1/balance) and test/live mode as expected
  * Supabase Storage bucket exists and is PRIVATE
  * Resend key valid (GET /domains) and the EMAIL_FROM domain is verified
  * PUBLIC_BASE_URL reachable (GET /api/v1/health)
  * every attached business domain: DNS resolves and HTTPS serves (GET /robots.txt)

Exit code 0 = all required checks passed.
"""

import sys
from dataclasses import dataclass

import httpx
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from app.config import Settings
from app.db.migrate import _config as alembic_config
from app.integrations.storage import StorageError, SupabaseStorage
from app.integrations.stripe_client import StripeClient, StripeError, get_stripe


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    required: bool = True


def _head_revision() -> str:
    return ScriptDirectory.from_config(alembic_config("sqlite://")).get_current_head() or ""


def check_config(settings: Settings) -> list[Check]:
    problems = settings.external_actions_problems()
    out = [Check("configuration", not problems,
                 "complete" if not problems else "missing/invalid: " + ", ".join(problems))]
    out.append(Check("external actions flag", True,
                     "EXTERNAL_ACTIONS_ENABLED=" + str(settings.external_actions_enabled).lower()
                     + ("" if settings.external_actions_enabled else " (publishing/checkout stay off)"),
                     required=False))
    return out


def check_database(settings: Settings) -> list[Check]:
    out: list[Check] = []
    engine = create_engine(settings.database_url)
    try:
        with engine.connect() as conn:
            current = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            head = _head_revision()
            out.append(Check("database migrations", current == head,
                             f"at {current}" + ("" if current == head else f", expected {head} (run alembic upgrade head)")))
            if engine.dialect.name == "postgresql":
                row = conn.execute(text(
                    "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
                )).one()
                safe = not row[1] and not row[2]
                out.append(Check("row-level security role", safe,
                                 f"role '{row[0]}' superuser={row[1]} bypassrls={row[2]}"
                                 + ("" if safe else " -> use the solo_app role from deploy/supabase_setup.sql")))
            else:
                out.append(Check("database engine", settings.app_env != "production",
                                 "SQLite (fine for local testing only)"))
    except Exception as exc:  # noqa: BLE001
        out.append(Check("database", False, f"{exc.__class__.__name__}: {str(exc)[:200]}"))
    finally:
        engine.dispose()
    return out


def check_stripe(settings: Settings, transport: httpx.BaseTransport | None = None) -> list[Check]:
    if settings.stripe_secret_key is None:
        return [Check("stripe", False, "STRIPE_SECRET_KEY not set")]
    client = (
        StripeClient(secret_key=settings.stripe_secret_key.get_secret_value(),
                     api_base=settings.stripe_api_base, transport=transport)
        if transport is not None
        else get_stripe(settings)
    )
    try:
        balance = client.retrieve_balance()
    except StripeError as exc:
        return [Check("stripe", False, str(exc))]
    mode = "LIVE" if balance.get("livemode") else "test"
    out = [Check("stripe key", True, f"valid ({mode} mode)")]
    if settings.stripe_webhook_secret is None:
        out.append(Check("stripe webhook secret", False, "STRIPE_WEBHOOK_SECRET not set"))
    else:
        ok = settings.stripe_webhook_secret.get_secret_value().startswith("whsec_")
        out.append(Check("stripe webhook secret", ok, "set" if ok else "should start with whsec_"))
    return out


def check_storage(settings: Settings, transport: httpx.BaseTransport | None = None) -> list[Check]:
    if settings.storage_backend == "local":
        return [Check("storage", settings.app_env != "production",
                      f"local disk at {settings.deliverables_storage_dir} (local testing only)")]
    if settings.supabase_url is None or settings.supabase_service_role_key is None:
        return [Check("storage", False, "SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set")]
    store = SupabaseStorage(url=settings.supabase_url,
                            service_role_key=settings.supabase_service_role_key.get_secret_value(),
                            bucket=settings.supabase_storage_bucket, transport=transport)
    try:
        info = store.bucket_info()
    except StorageError as exc:
        return [Check("storage bucket", False, f"{exc} (create it with deploy/supabase_setup.sql)")]
    private = info.get("public") is False
    return [Check("storage bucket", private,
                  f"'{settings.supabase_storage_bucket}' exists, "
                  + ("private" if private else "PUBLIC - make it private"))]


def check_email(settings: Settings, transport: httpx.BaseTransport | None = None) -> list[Check]:
    if settings.email_provider == "console":
        return [Check("email", settings.app_env != "production",
                      "console mode: delivery emails are logged, not sent (local testing only)")]
    if settings.resend_api_key is None or not settings.email_from:
        return [Check("email", False, "RESEND_API_KEY / EMAIL_FROM not set")]
    try:
        with httpx.Client(timeout=15.0, transport=transport) as c:
            r = c.get(f"{settings.resend_api_base.rstrip('/')}/domains",
                      headers={"Authorization": f"Bearer {settings.resend_api_key.get_secret_value()}"})
    except httpx.HTTPError as exc:
        return [Check("email", False, f"Could not reach Resend: {exc.__class__.__name__}")]
    if r.status_code >= 400:
        return [Check("email", False, f"Resend rejected the key ({r.status_code})")]
    sender_domain = settings.email_from.rsplit("@", 1)[-1].strip(" >").lower()
    domains = {d.get("name", "").lower(): d.get("status") for d in (r.json().get("data") or [])}
    status = domains.get(sender_domain)
    return [Check("email sender domain", status == "verified",
                  f"{sender_domain}: {status or 'not added in Resend'}")]


def check_public_url(settings: Settings, transport: httpx.BaseTransport | None = None) -> list[Check]:
    if settings.public_base_url is None:
        return [Check("public URL", False, "PUBLIC_BASE_URL not set")]
    try:
        with httpx.Client(timeout=10.0, transport=transport) as c:
            r = c.get(f"{settings.public_base_url}/api/v1/health")
        ok = r.status_code == 200
        detail = f"{settings.public_base_url} -> HTTP {r.status_code}"
    except httpx.HTTPError as exc:
        ok, detail = False, f"{settings.public_base_url} unreachable ({exc.__class__.__name__})"
    return [Check("public URL", ok, detail + ("" if ok else " (is the API running?)"), required=False)]


def check_domains(settings: Settings, *, resolver=None, transport: httpx.BaseTransport | None = None) -> list[Check]:
    """Milestone 11: DNS + HTTPS status of every attached custom domain (read-only).

    Reads the public ``website_routes`` table only, so it works under the RLS app role.
    Domain problems never block go-live (``required=False``)."""
    from app.websites.domains import check_domain

    try:
        engine = create_engine(settings.database_url)
        try:
            with engine.connect() as conn:
                hosts = [r[0][5:] for r in conn.execute(
                    text("SELECT route_key FROM website_routes WHERE route_key LIKE 'host:%' ORDER BY route_key")
                )]
        finally:
            engine.dispose()
    except Exception as exc:  # noqa: BLE001
        return [Check("custom domains", False, f"could not list domains ({exc.__class__.__name__})", required=False)]
    if not hosts:
        return [Check("custom domains", True, "none attached", required=False)]
    out = []
    for host in hosts:
        res = check_domain(host, resolver=resolver, transport=transport)
        ok = res["check_status"] == "live"
        detail = res.get("detail") or res["check_status"]
        out.append(Check(f"domain {host}", ok, f"{res['check_status']}: {detail}", required=False))
    return out


def run(settings: Settings) -> list[Check]:
    checks: list[Check] = []
    for fn in (check_config, check_database, check_stripe, check_storage, check_email, check_public_url,
               check_domains):
        checks.extend(fn(settings))
    return checks


def main() -> int:
    try:
        settings = Settings()
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL  configuration: {exc}")
        return 1
    print(f"Preflight for APP_ENV={settings.app_env} (read-only; nothing is created or charged)\n")
    checks = run(settings)
    for c in checks:
        tag = "PASS" if c.ok else ("FAIL" if c.required else "WARN")
        print(f"{tag:5} {c.name}: {c.detail}")
    failed = [c for c in checks if c.required and not c.ok]
    print("\n" + ("All required checks passed." if not failed else f"{len(failed)} required check(s) failed."))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
