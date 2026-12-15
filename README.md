# Solo Business AI

A central management platform for a portfolio of small businesses run with
the help of AI agents.

**Current status: Milestone 8, Portfolio Manager Orchestration, Background Worker & Marketing Agent.**
Milestone 8 makes the Portfolio Manager the central dispatcher: `Research → Portfolio Manager (evaluates, ranks, assigns) → Product → Marketing → Approval Inbox`. It adds task lineage (parent task, dependency, priority, workflow depth), a standalone PostgreSQL-backed background worker, portfolio-wide daily and monthly estimated AI spend caps on top of per-task limits, loop-prevention caps, a Marketing Agent (storefront listing, SEO keywords, promo copy and a PNG preview image rendered locally with Pillow, or optionally with the OpenAI Image API), business-scoped persistent memory (`business_memory`, PostgreSQL RLS), and an **Orchestrator** dashboard page. Milestones 1–7 (schema/RLS, approval governance, bounded runtime, dashboard, live/mock agents, deliverables + QA) remain unchanged.

External publishing remains locked off (`EXTERNAL_ACTIONS_ENABLED=false`) and offline mock mode remains the default (`AGENT_PROVIDER=mock`).

---

## What Milestones 1 & 2 guarantee

| Requirement | How it is enforced |
|---|---|
| Emergency stop is **active** on first setup | Migration `0001_foundation` creates the state row with the stop on and records it in the audit log |
| Only the authenticated owner can activate or clear it | Endpoints need a valid HS256 JWT (`aud=authenticated`, `role=authenticated`) whose `sub` equals `OWNER_USER_ID`. If auth is not configured, endpoints return **503**; they never become open. |
| Every change needs a reason and is audited | The reason must be 10 to 1000 characters after trimming. The state change and audit insert happen in **one transaction**, so a failed audit write rolls back the change. |
| Audit log is append-only and preserved on archive | Database triggers block `UPDATE`, `DELETE` and (on PostgreSQL) `TRUNCATE` on `audit_logs`. Businesses cannot be hard-deleted; archiving sets `status = 'archived'` and keeps all audit history intact. |
| Strict business isolation + owner portfolio view | PostgreSQL `ENABLE` + `FORCE ROW LEVEL SECURITY` fails closed when no scope is set, isolates single-business scope to one `business_id`, and supports an explicitly authorised `owner_all` portfolio scope. Composite foreign keys also block cross-business links at the database level. |
| Fixed-precision decimals for all money | Every financial and cost column uses fixed-precision storage (`NUMERIC(14, 2)` / `NUMERIC(12, 6)` on PostgreSQL; exact quantized text on SQLite). Python floats are rejected. Actual `financial_entries` and estimated `ai_usage_costs` live in separate tables. |
| Agents and external actions stay disabled | `AGENT_EXECUTION_ENABLED` and `EXTERNAL_ACTIONS_ENABLED` are locked to `false`; the app refuses to start if either is `true`. Clearing the stop does **not** enable them. |
| Stop blocks claims, checkpoints and external actions | `assert_can_claim_task`, `assert_agent_checkpoint` and `assert_external_action_allowed` read the stop fresh from the database every time. If the state row is missing, they treat the stop as active. |
| Tests never touch a live database | Each test uses a new temporary SQLite file, or a **local** PostgreSQL database whose name contains `test`. PostgreSQL RLS tests run under a dedicated non-superuser, `NOBYPASSRLS` role. |
| No paid services needed | OpenAI, Supabase, Langfuse and Railway settings are all optional and unused |

---

## Project layout

```text
solo-business-ai/
├── .env.example                 # Placeholder-only environment template
├── .gitignore
├── docker-compose.yml           # Local PostgreSQL + API (+ optional test DB)
├── README.md
└── backend/
    ├── Dockerfile               # Portable image (local Docker / Railway)
    ├── .dockerignore
    ├── alembic.ini              # Migration config (no credentials stored)
    ├── pyproject.toml           # Project metadata + pytest settings
    ├── requirements.txt         # Runtime dependencies
    ├── requirements-dev.txt     # + test dependencies
    ├── app/
    │   ├── main.py              # FastAPI app factory
    │   ├── config.py            # Settings, validation, capability locks
    │   ├── api/
    │   │   ├── deps.py          # Shared dependencies (settings, DB session)
    │   │   └── v1/
    │   │       ├── health.py    # GET /api/v1/health
    │   │       └── system.py    # Owner-only emergency stop endpoints
    │   ├── auth/owner.py        # Owner JWT verification (fails closed)
    │   ├── services/
    │   │   └── emergency_stop.py  # State changes + enforcement guards
    │   ├── db/
    │   │   ├── models.py        # system_state, audit_logs
    │   │   ├── session.py       # Engine + session factory
    │   │   ├── migrate.py       # Programmatic migrations (tests)
    │   │   ├── safety.py        # Test-database safety check
    │   │   └── migrations/      # Alembic env + 0001_foundation
    │   └── cli/dev_token.py     # Local-only owner token generator
    └── tests/                   # Automated test suite
```

---

## Running locally (no Docker)

Requires Python 3.12 or newer. The commands below are for macOS/Linux. Windows
PowerShell commands follow.

```bash
# 1. Install dependencies (a virtual environment is recommended)
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

# 2. Create your environment file
cp ../.env.example ../.env
python -c "import secrets; print(secrets.token_urlsafe(48))"   # paste as AUTH_JWT_SECRET
python -c "import uuid; print(uuid.uuid4())"                    # paste as OWNER_USER_ID

# 3. Create the database schema (SQLite file backend/local_dev.db by default)
alembic upgrade head

# 4. Start the API
uvicorn app.main:create_app --factory --reload --port 8000
```

Then:

```bash
# Public health check
curl http://localhost:8000/api/v1/health

# Owner token (local development only; refuses unless APP_ENV=development)
TOKEN=$(python -m app.cli.dev_token --minutes 30)

# Read the emergency stop
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/api/v1/system/emergency-stop

# Clear it (reason required, audited)
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"reason": "Owner verified local setup"}' \
  http://localhost:8000/api/v1/system/emergency-stop/clear

# Activate it again (reason required, audited)
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"reason": "Halting all activity for review"}' \
  http://localhost:8000/api/v1/system/emergency-stop/activate
```

Interactive API docs: http://localhost:8000/docs (disabled when `APP_ENV=production`).

### Windows PowerShell

Run these commands from `solo-business-ai\backend`. Run each line separately;
older PowerShell versions do not support `&&`:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
Copy-Item ..\.env.example ..\.env
python -c "import secrets; print(secrets.token_urlsafe(48))"
python -c "import uuid; print(uuid.uuid4())"
notepad ..\.env
alembic upgrade head
uvicorn app.main:create_app --factory --reload --port 8000
```

Copy the output of the first Python command into `AUTH_JWT_SECRET` in the
`.env` file, and the second into `OWNER_USER_ID`. Save the file before running
the migration. If PowerShell blocks virtual-environment activation, run
`Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` once in that
PowerShell window, then retry the activation command.

## Running the Streamlit Dashboard (Windows PowerShell)

Keep the FastAPI backend running on port 8000 in your first PowerShell window, then open a second PowerShell window:

```powershell
cd solo-business-ai\backend
.\.venv\Scripts\Activate.ps1
python -m app.cli.dev_token --minutes 60
pip install -r ..\dashboard\requirements.txt
cd ..\dashboard
streamlit run app.py
```

Copy the printed token and paste it into **Owner Bearer Token** in the dashboard sidebar at http://localhost:8501.

## Configuring Live OpenAI Agents (when you are ready)

By default, `AGENT_PROVIDER=mock` and `AGENT_EXECUTION_ENABLED=false`, so no money is spent and no API key is needed. When you are ready to run live agents against OpenAI:

1. Set a small hard monthly spending cap in your OpenAI billing dashboard (for example $5–$10).
2. Edit your local `solo-business-ai/.env` file (never commit it):
   ```dotenv
   AGENT_PROVIDER=openai
   AGENT_EXECUTION_ENABLED=true
   OPENAI_API_KEY=sk-...
   OPENAI_MODEL_RESEARCH=gpt-6-luna
   OPENAI_MODEL_PRODUCT=gpt-6.1-sol
   OPENAI_MODEL_PORTFOLIO_MANAGER=gpt-6.1-sol
   OPENAI_MODEL_MARKETING=gpt-6.1-sol
   OPENAI_MODEL_GROWTH=gpt-6.1-sol
   # Optional, off by default: OpenAI Image API for marketing previews
   # OPENAI_IMAGE_GENERATION_ENABLED=true
   # OPENAI_MODEL_IMAGE=gpt-image-2
   OPENAI_WEB_SEARCH_ENABLED=true
   OPENAI_WEB_SEARCH_COST_PER_CALL_USD=0.025000
   DEFAULT_TASK_COST_LIMIT_USD=0.50
   ```
3. Restart the FastAPI backend (`uvicorn app.main:create_app --factory --reload --port 8000`).
4. In the Streamlit dashboard (**Portfolio Overview**), explicitly clear the Global Emergency Stop with a reason.
5. Queue a task under **Products & Tasks** and click **Run Task**. Any proposed external action (publishing, launching, spending) stops in **Approval Inbox** (`awaiting_approval`) and never executes automatically.

## Portfolio Manager orchestration & background worker (Milestone 8)

How work flows:

1. You queue a **Research** task (Products & Tasks).
2. When it completes, the orchestrator queues a **Portfolio Manager** evaluation task containing the research findings.
3. The Portfolio Manager decides `proceed` or `reject`, ranks the work and assigns follow-up tasks (normally **Product**, then **Marketing**, which depends on Product).
4. With `STANDING_AUTO_HANDOVER_ENABLED=false` (default) the assignment plan waits in the **Approval Inbox**. Approving it lets the worker run the assigned tasks; rejecting it cancels them.
5. Product and Marketing deliverables always stop in the Approval Inbox. The worker continues to the next dependent task only after you approve.

Run the worker (second PowerShell window, from `solo-business-ai\backend`, venv active):

```powershell
python -m app.agents.worker
```

Run a single step and exit:

```powershell
python -m app.agents.worker --once
```

Stop it with Ctrl+C. All state lives in the database, so restarting is safe. The dashboard **Orchestrator** page shows spend vs caps, the runnable queue, business memory, and has a **Run one orchestrator step** button (same code path, for when the worker is not running). With Docker, `docker compose up` also starts a `worker` service.

Safety limits (all in `.env`; see `.env.example`):

| Setting | Default | Purpose |
|---|---|---|
| `DAILY_AI_COST_LIMIT_USD` | `2.00` | Portfolio-wide estimated AI spend cap per UTC day |
| `MONTHLY_AI_COST_LIMIT_USD` | `20.00` | Portfolio-wide estimated AI spend cap per calendar month |
| _(per business)_ `monthly_budget_usd` | none | Optional per-business estimated AI spend cap per calendar month, set on the business. A business whose remaining budget cannot cover its next task's cost limit is skipped (other businesses keep running). Shown on the Orchestrator page. Counts only estimated AI usage, never actual financial entries. |

Several workers can share one queue. On PostgreSQL the claim step (read spend, pick a task, mark it claimed) is serialised with a transaction-level advisory lock and rows are locked with `FOR UPDATE SKIP LOCKED`, so no task is run twice. Tasks already claimed or running reserve the unspent part of their cost limit, so racing workers cannot together exceed the daily/monthly caps or a business budget.
| `DEFAULT_TASK_COST_LIMIT_USD` | per-task | A task only starts if its own limit fits in the remaining daily and monthly budget |
| `MAX_WORKFLOW_DEPTH` | `4` | Stops handover chains from growing without limit |
| `MAX_AGENT_TASKS_PER_BUSINESS_PER_DAY` | `20` | Caps agent-created tasks per business per day |
| `MAX_ASSIGNMENTS_PER_DECISION` | `5` | Caps tasks one Portfolio Manager decision can create |
| `WORKER_POLL_INTERVAL_SECONDS` | `15` | Idle wait between worker checks |
| `STANDING_AUTO_HANDOVER_ENABLED` | `false` | Standing permission for routine **internal** assignments only; external publishing and spending always need approval |
| `OPENAI_IMAGE_GENERATION_ENABLED` | `false` | Opt-in OpenAI Image API for marketing previews (cost recorded as estimated AI usage; skipped if it would exceed the task limit). Requires `OPENAI_MODEL_IMAGE` |

The worker also obeys the global emergency stop, `AGENT_EXECUTION_ENABLED`, and paused/archived businesses on every step. Dependencies can only point to earlier tasks in the same business, so plans cannot loop.

## Generators, Finance Agent and Growth Agent (Milestone 9)

### Deliverable generators

The Product Agent picks the generator that fits the business. All output goes through automated QA and then the Approval Inbox.

| Key | Output | Notes |
|---|---|---|
| `excel_job_manager` | Job/quote/invoice workbook | Ready-made small-business template |
| `spreadsheet_builder` | Any multi-sheet `.xlsx` (trackers, planners, calculators) | Blank + worked-example versions. Formulas may only reference the same row and a short list of safe functions; user text is stored as plain text, so formula injection is inert |
| `pdf_document` | PDF guide, ebook, manual, report or checklist | ReportLab; QA reads the text back and flags fake claims and placeholders |
| `html_landing_page` | Self-contained landing/sales/waitlist page | No scripts or external resources; the button link must be `https://` or `#` |

Invalid generator input is rejected with `422`. In the dashboard (**Deliverables → Manual Generate**) you can paste a JSON context for these generators.

### Finance Agent (deterministic, free)

The Finance Agent never calls an AI model and records no AI cost. It computes, with exact decimals:

* actual revenue, expenses, net and net margin per currency (this month and all time), expenses by category and revenue by product;
* estimated AI spend for the month, shown separately from actual money, and the share of the business's monthly AI budget used;
* AI spend as a % of revenue, only when you have set `FINANCE_FX_RATES_TO_USD` for every revenue currency (otherwise it says why it is unavailable);
* alerts: AI budget nearly used / used up, portfolio daily or monthly cap reached, net loss, AI spend ratio above the threshold, AI spend with no revenue yet.

Every agent (including the Portfolio Manager) now receives this report in its context. Queue a `finance` task to save a monthly snapshot into business memory, or open **Finance & AI Costs → Finance Report** in the dashboard. The accounting CSV contains actual ledger entries only.

### Growth Agent

A `growth` task reviews actual performance (finance report, deliverables, memory) and proposes product v2s, bundles, pricing changes, research requests, or pausing a product. It never creates work directly: the orchestrator turns its proposals into a Portfolio Manager evaluation task, and the Portfolio Manager decides what to assign (plans still wait in the Approval Inbox unless standing permission is on). Growth uses AI budget like other live agents; Finance does not.

## AI Command Centre (agent monitoring)

The dashboard opens on **AI Command Centre**: a live, auto-refreshing (5–60 s) view of every agent ordered by rank in the chain of command:

| Rank | Agent | Role |
|---|---|---|
| #1 | Portfolio Manager | Commander and sole dispatcher |
| #2 | Finance Agent | Advisor (deterministic, no AI cost) |
| #3 | Growth Agent | Advisor |
| #4 | Research Agent | Operator |
| #5 | Product Agent | Operator |
| #6 | Marketing Agent | Operator (paid ads only via the Approval Inbox) |
| #7 | Website Agent | Operator (site publishing and domains only via the Approval Inbox) |

It shows system health (emergency stop, execution flag, provider, open tasks, pending approvals, last activity, AI spend vs daily/monthly caps), an org chart coloured by live state (working / awaiting approval / queued / idle / stopped), a ranked leaderboard (queue, 7-day runs, success rate, failures, average duration and turns, tokens, estimated cost today/month), a card per agent with its current tasks, configured model and last output/telemetry, and a recent-activity feed. Data comes from the read-only owner endpoint `GET /api/v1/agents/overview`; every figure is from database rows (no estimates beyond the existing AI cost estimates).

## First live storefront: Stripe Checkout + signed delivery (Milestone 10)

Approved products go live as public storefront pages, sell through **Stripe
Checkout**, and are delivered automatically by email with an expiring download
link. Revenue, Stripe fees and refunds are booked into `financial_entries`
(`source='stripe'`, `external_ref` = Stripe id) from **verified Stripe webhooks
only**; estimated AI costs stay in `ai_usage_costs`.

How a sale flows:

1. The Marketing Agent's assets are approved in the Approval Inbox. The
   platform proposes a `publish_listing` approval automatically (title, copy,
   price, files, preview image). You can also propose one on **Storefront &
   Orders → Propose a listing**.
2. You approve it. With `EXTERNAL_ACTIONS_ENABLED=true` it executes straight
   away: a Stripe Product and Price are created (each call carries a
   deterministic `Idempotency-Key`, so a retry never creates duplicates) and
   the page goes live at `PUBLIC_BASE_URL/store/<slug>`. If Stripe fails, the
   approval shows **failed** with the error and a **Retry** button.
3. A buyer clicks **Buy now** → Stripe Checkout → pays.
4. Stripe sends `checkout.session.completed` to `/webhooks/stripe`. The
   signature is verified, the event is de-duplicated (`stripe_events`), an
   order and a revenue entry are written, and the buyer is emailed a link to
   `/d/<token>` (72 h, 10 downloads by default). Files are served from the
   PRIVATE bucket through 2-minute signed URLs.
5. `charge.updated` (sent once Stripe has the balance transaction) books the Stripe fee as an expense;
   `charge.refunded` books the refund and revokes the download link.

Safety rules that still apply: nothing is published without an approved
approval; the emergency stop, business pause and `EXTERNAL_ACTIONS_ENABLED`
block publishing **and** checkout; delivery during an emergency stop is held
as `pending` and you release it with **Deliver now** on the Orders tab.
Unpublishing is also an approval (`unpublish_listing`); it archives the Stripe
Price and takes the page down. Live Stripe keys are refused unless
`APP_ENV=production` and `STRIPE_LIVE_MODE_ENABLED=true`.

### Step 1 — Full local test (Stripe test mode, no real money, no email sent)

Everything runs on your PC. Stripe is in **test mode**, delivery emails are
printed in the API window (`EMAIL_PROVIDER=console`) and files stay on disk
(`STORAGE_BACKEND=local`).

One-time:

1. Create a free Stripe account, stay in **Test mode**, and copy the secret
   key (`sk_test_...`) from Developers → API keys.
2. Install the Stripe CLI: download `stripe_<version>_windows_x86_64.zip` from
   https://github.com/stripe/stripe-cli/releases/latest, unzip `stripe.exe`
   into a folder on your PATH (or `scoop install stripe`), then run
   `stripe login`.

Window 1 — forward webhooks to your local API and copy the `whsec_...` it
prints:

```powershell
stripe listen --forward-to localhost:8000/webhooks/stripe
```

Edit `.env` (in `solo-business-ai\`):

```
APP_ENV=development
STRIPE_SECRET_KEY=sk_test_...
STRIPE_WEBHOOK_SECRET=whsec_...          # from stripe listen
PUBLIC_BASE_URL=http://localhost:8000
EMAIL_PROVIDER=console
STORAGE_BACKEND=local
EXTERNAL_ACTIONS_ENABLED=true
```

Window 2 — API (from `solo-business-ai\backend`):

```powershell
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
alembic upgrade head
python -m app.cli.preflight
uvicorn app.main:create_app --factory --port 8000
```

Window 3 — dashboard (from `solo-business-ai\backend`):

```powershell
.\.venv\Scripts\Activate.ps1
python -m app.cli.dev_token --minutes 240
cd ..\dashboard
streamlit run app.py
```

Then in the dashboard (http://localhost:8501, paste the token):

1. **Portfolio Overview**: clear the emergency stop (it starts active).
2. **Businesses**: create a test business.
3. **Deliverables**: generate a product file (or let the agents do it).
4. **Storefront & Orders → Propose a listing**: pick the file, price `5.00`.
5. **Approval Inbox**: approve it. It shows `Live: http://localhost:8000/store/<slug>`.
6. Open that page, click **Buy now**, pay with card `4242 4242 4242 4242`,
   any future expiry, any CVC, any postcode.
7. Window 1 shows the webhooks; window 2 prints the delivery email with the
   download link. Open it and download the file.
8. **Storefront & Orders → Orders** shows the order, the Stripe fee and
   delivery `sent`; **Finance** shows the revenue and fee entries.
9. Refund it in the Stripe Dashboard (test mode). The refund appears in
   Finance and the download link stops working (HTTP 410).

Docker alternative: `docker compose up --build` runs PostgreSQL, the API,
the worker and the dashboard with the same `.env` (the API and worker share a
`deliverables` volume). Run `stripe listen` on the host exactly as above.

### Step 2 — Production: Supabase + Railway

**Supabase** (free tier is fine):

1. Create a project. Authentication → Users → **Add user** (your email and a
   password). Copy the user's id → `OWNER_USER_ID`.
2. SQL Editor: open `deploy/supabase_setup.sql`, replace
   `CHANGE_ME_STRONG_PASSWORD`, and **run it after the first Railway deploy**
   (it needs the tables; re-running it is safe). It creates the
   `solo_app` role (`NOSUPERUSER NOBYPASSRLS`), grants it data access only,
   removes `anon`/`authenticated` access to the platform tables, and creates
   the PRIVATE `deliverables` bucket.
3. From Connect → **Session pooler** (port 5432, IPv4) copy the connection
   string twice: as `postgres` → `MIGRATION_DATABASE_URL`, and with user
   `solo_app.<project-ref>` and your new password → `DATABASE_URL`.
4. Project Settings → API: copy the URL, `anon` key and `service_role` key.
   For tokens: if your project uses the legacy JWT secret, set
   `AUTH_JWT_SECRET`; otherwise set
   `AUTH_JWKS_URL=https://<ref>.supabase.co/auth/v1/.well-known/jwks.json`.

**Resend**: add and verify your sending domain, create an API key, and set
`EMAIL_FROM` to an address on that domain.

**Railway** — one project, three services from this GitHub repo:

| Service | Root directory | Config file | Notes |
|---|---|---|---|
| `api` | `/solo-business-ai/backend` | `/solo-business-ai/backend/railway.api.json` | Generate a public domain. Runs migrations on start. |
| `worker` | `/solo-business-ai/backend` | `/solo-business-ai/backend/railway.worker.json` | No public domain. |
| `dashboard` | `/solo-business-ai/dashboard` | `/solo-business-ai/dashboard/railway.json` | Generate a public domain. |

Variables for `api` **and** `worker` (use Railway shared variables):

```
APP_ENV=production
DATABASE_URL=postgresql://solo_app.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres
MIGRATION_DATABASE_URL=postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres
AUTH_JWT_SECRET=... or AUTH_JWKS_URL=...
AUTH_JWT_ISSUER=https://<ref>.supabase.co/auth/v1
OWNER_USER_ID=<your Supabase user id>
SUPABASE_URL=https://<ref>.supabase.co
SUPABASE_SERVICE_ROLE_KEY=...
STORAGE_BACKEND=supabase
PUBLIC_BASE_URL=https://<api-service>.up.railway.app
STRIPE_SECRET_KEY=sk_test_...        # keep TEST until the production dry run passes
STRIPE_WEBHOOK_SECRET=whsec_...      # from the Stripe webhook endpoint below
EMAIL_PROVIDER=resend
RESEND_API_KEY=...
EMAIL_FROM=Your Shop <orders@yourdomain.com>
AGENT_EXECUTION_ENABLED=true          # when you want the worker to run agents
EXTERNAL_ACTIONS_ENABLED=false        # turn on after preflight passes
```

Variables for `dashboard`:

```
API_BASE_URL=https://<api-service>.up.railway.app
SUPABASE_URL=https://<ref>.supabase.co
SUPABASE_ANON_KEY=...                 # public anon key only, never service_role
```

Stripe Dashboard → Developers → Webhooks → **Add endpoint**:
`https://<api-service>.up.railway.app/webhooks/stripe`, events
`checkout.session.completed`, `checkout.session.async_payment_succeeded`,
`charge.updated`, `charge.refunded`. Copy its signing
secret into `STRIPE_WEBHOOK_SECRET`.

Go-live checklist:

1. Deploy. Run `deploy/supabase_setup.sql`. Redeploy `api` and `worker`.
2. Railway `api` service → open a shell (or `railway run` locally) and run
   `python -m app.cli.preflight`. It is read-only and must print
   `All required checks passed.` (it checks config, migrations, that the DB
   role cannot bypass RLS, the Stripe key, the private bucket, the Resend
   domain and the public URL).
3. Set `EXTERNAL_ACTIONS_ENABLED=true`, redeploy, sign in to the dashboard
   with your Supabase email and password.
4. Production dry run with the **test** key: publish, buy with 4242, receive
   the real email, download, refund.
5. Switch to live: create the live webhook endpoint, set the `sk_live_`/
   `rk_live_` key and its `whsec_`, set `STRIPE_LIVE_MODE_ENABLED=true`,
   redeploy, run preflight again (it prints `LIVE mode`). Listings published
   in test mode must be published again in live mode (Stripe test and live
   objects are separate).

## Business websites & custom domains (Milestone 11)

Every business gets its own themed website built by the **Website Agent**
(model: `OPENAI_MODEL_WEBSITE`; the offline mock builds one from the same data
for free). The site is server-rendered by the API, so there is nothing extra to
deploy.

How it works:

1. When a business's **first product goes live**, the Portfolio Manager queues
   a Website Agent task. You can also ask for a new design on **Websites →
   Redesign** (one open task at a time; `MAX_WEBSITE_TASKS_PER_BUSINESS_PER_DAY`, default 3).
2. The agent returns a strict `website_spec` (brand name, colours, font
   pairing, home/about/contact copy, legal pages, SEO). It is validated and
   sanitised: unknown fields, invalid colours and invented social proof
   (customer counts, ratings, stars, testimonials, "as seen on") are rejected,
   and all HTML is stripped. Product names, prices and pages come only from
   **live listings**. Refund, terms and privacy pages are clearly marked as
   **templates for the owner to review**.
3. A `publish_website` approval appears in the Approval Inbox. Preview any
   version (draft, pending, live, old) on the **Websites** page first.
   Approving publishes it (all approval gates apply, including
   `EXTERNAL_ACTIONS_ENABLED`); the previous version is kept as `superseded`.
   **Rejecting keeps the current live site** and turns the new version into a
   draft you can propose again later.
4. The site is live at `PUBLIC_BASE_URL/s/<business-slug>` with: home,
   `/products` (live listings only), `/p/<listing-slug>` with **Buy now**
   (the same Stripe Checkout), `/about`, `/contact`, `/legal/refunds|terms|privacy`,
   `/sitemap.xml` and `/robots.txt`. The old `/store/<slug>` links redirect
   to the product page on the business's site. Stripe success/cancel URLs and
   download links in buyer emails use the business's own site address.
5. A paused or archived business shows a "not available" page and checkout
   is refused. Already-paid download links keep working.

### Custom domains

1. In the dashboard: **Websites → Domains → Add a custom domain** (e.g.
   `www.yourshop.com`). This creates an `attach_domain` approval and shows
   the DNS records.
2. In Railway: API service → Settings → Networking → **Custom Domain** → add
   the same hostname. Copy the CNAME target Railway shows into
   `SITE_CNAME_TARGET` (optional; it fills in the dashboard instructions).
3. At your DNS provider create the CNAME (and any TXT verification record
   Railway lists). Apex domains need an ALIAS/ANAME/flattened CNAME, or use `www`.
4. Approve the request in the Approval Inbox, then press **Check DNS / HTTPS**.
   Once the check reports **live over HTTPS**, the primary domain becomes the
   site's canonical address and is used for checkout and download links.
   Until then, buyers keep using `PUBLIC_BASE_URL/s/<slug>`.
5. Requests on a custom domain can reach only that business's site; the
   owner API, other businesses and unknown hostnames return 404. Removing a
   domain (no approval needed) stops routing immediately.

Windows PowerShell (one command per line), after pulling this milestone:

```powershell
cd solo-business-ai\backend
.\.venv\Scripts\Activate.ps1
alembic upgrade head
python -m pytest -q
uvicorn app.main:create_app --factory --port 8000
```

In a second PowerShell window, run the worker so the Website Agent picks up its task:

```powershell
cd solo-business-ai\backend
.\.venv\Scripts\Activate.ps1
python -m app.agents.worker
```

To check every attached domain (read-only; domain problems are warnings, not failures):

```powershell
cd solo-business-ai\backend
python -m app.cli.preflight
```

On Supabase, re-run `deploy/supabase_setup.sql` after deploying this
milestone so `solo_app` gets access to the new website tables.

## Running locally with Docker

```bash
cp .env.example .env          # set POSTGRES_PASSWORD, AUTH_JWT_SECRET, OWNER_USER_ID
docker compose up --build     # API :8000, dashboard :8501, worker; migrations run automatically
```

---

## Running the tests

From `solo-business-ai/backend`:

```bash
# Default: each test gets its own temporary SQLite database
python -m pytest -v
```

Optionally, run the same suite against PostgreSQL to verify the
PostgreSQL-specific triggers. Use a throwaway local database:

```bash
docker compose --profile test up -d postgres-test        # from solo-business-ai/
TEST_DATABASE_URL=postgresql://solo:solo_test_only@localhost:55432/solo_test \
  python -m pytest -v                                    # from backend/
docker compose --profile test down
```

The suite refuses to start if `TEST_DATABASE_URL` points anywhere other than
a local database whose name contains `test`. Each test rebuilds the schema
from scratch using the real migrations.

---

## API (Milestones 1–11, main endpoints)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/v1/health` | none | Liveness and database connectivity (`503` if the DB is unreachable) |
| GET | `/api/v1/system/emergency-stop` | owner | Current stop state and capability flags |
| POST | `/api/v1/system/emergency-stop/activate` | owner | Activate the stop. Body: `{"reason": "..."}` |
| POST | `/api/v1/system/emergency-stop/clear` | owner | Clear the stop. Body: `{"reason": "..."}` |
| POST | `/api/v1/businesses` | owner | Create a business (audited atomically) |
| GET | `/api/v1/businesses` | owner | List businesses (optional `?status=...`; empty list when none exist) |
| GET | `/api/v1/businesses/{business_id}` | owner | Fetch one business |
| PATCH | `/api/v1/businesses/{business_id}` | owner | Update or archive (`status: "archived"`) a business (audited atomically) |
| POST | `/api/v1/businesses/{business_id}/pause` | owner | Pause a business (requires reason; blocks operational writes and approval execution) |
| POST | `/api/v1/businesses/{business_id}/resume` | owner | Resume a paused business (requires reason) |
| POST / GET / PATCH | `/api/v1/businesses/{business_id}/products` | owner | Create, list, fetch, and update business-scoped products |
| POST / GET / PATCH | `/api/v1/businesses/{business_id}/tasks` | owner | Create (blocked while paused), list, fetch, and update/cancel tasks |
| GET | `/api/v1/approvals` | owner | Owner approval inbox across all businesses (`?status=`, `?business_id=`) |
| POST / GET | `/api/v1/businesses/{business_id}/approvals` | owner | Request (idempotent via `idempotency_key`, blocked while paused) or fetch an approval |
| POST | `/api/v1/approvals/{approval_id}/approve` | owner | Approve a pending request (requires reason, idempotent) |
| POST | `/api/v1/approvals/{approval_id}/reject` | owner | Reject a pending request (requires reason) |
| POST | `/api/v1/approvals/{approval_id}/execute` | owner | Idempotent execution gated by approval status, global emergency stop, business pause, and capability lock |
| POST / GET | `/api/v1/businesses/{business_id}/finance/entries` | owner | Record and list actual revenue/expenses (fixed-precision decimal) |
| GET | `/api/v1/businesses/{business_id}/finance/summary` | owner | Per-currency actual revenue/expense/net summary |
| POST / GET | `/api/v1/businesses/{business_id}/ai-usage` & `/rollup` | owner | Record estimated AI usage costs and view per-business rollup |
| GET | `/api/v1/portfolio/ai-usage/rollup` | owner | Owner-level portfolio estimated AI usage rollup |
| GET | `/api/v1/businesses/{business_id}/agent-runs` | owner | List or fetch bounded agent execution runs for a business |
| GET | `/api/v1/portfolio/agent-runs` | owner | Owner-level list of agent runs across all businesses |
| GET | `/api/v1/portfolio/overview` | owner | Explicitly authorised owner-level portfolio view across all businesses |
| GET | `/api/v1/orchestrator/status` | owner | Estimated AI spend vs daily/monthly caps, limits, and the runnable task queue |
| GET | `/api/v1/agents/overview` | owner | Every agent in rank order with live state, queue, success rate, latency, tokens, estimated cost and last output |
| POST | `/api/v1/orchestrator/tick` | owner | Run one orchestrator step (same logic as the background worker) |
| GET | `/api/v1/businesses/{business_id}/memory` | owner | Business-scoped persistent agent memory |
| GET | `/api/v1/businesses/{business_id}/finance/report?month=YYYY-MM` | owner | Deterministic P&L, margins, estimated AI spend and alerts |
| GET | `/api/v1/businesses/{business_id}/finance/export.csv?month=YYYY-MM` | owner | Accounting CSV of actual ledger entries only |
| GET | `/api/v1/portfolio/finance/report?month=YYYY-MM` | owner | Portfolio-wide finance report with per-business breakdown |
| POST | `/api/v1/businesses/{business_id}/storefront/listings/propose` | owner | Propose a listing (creates a `publish_listing` approval) |
| GET | `/api/v1/businesses/{business_id}/storefront/listings` | owner | Listings with public URLs and Stripe ids |
| POST | `/api/v1/businesses/{business_id}/storefront/listings/{listing_id}/unpublish` | owner | Propose unpublishing (approval) |
| GET | `/api/v1/businesses/{business_id}/storefront/orders` | owner | Orders, fees, refunds, delivery state |
| POST | `/api/v1/businesses/{business_id}/storefront/orders/{order_id}/deliver` | owner | Deliver now / resend the download link (revokes older links) |
| GET | `/store/{slug}`, `/store/{slug}/image` | public | Live product page and preview image |
| POST | `/store/{slug}/checkout` | public | Creates a Stripe Checkout Session (blocked by stop/pause/locks) |
| POST | `/webhooks/stripe` | Stripe signature | Orders, fees and refunds from verified events only |
| GET | `/d/{token}`, `/d/{token}/{deliverable_id}` | download token | Buyer download page; redirects to a short-lived signed URL |
| GET | `/api/v1/businesses/{business_id}/website` | owner | Live version/URL, versions, domains, open Website Agent task |
| GET | `/api/v1/businesses/{business_id}/website/versions/{version_id}/preview?page=` | owner | Rendered HTML preview of any version |
| POST | `/api/v1/businesses/{business_id}/website/redesign` | owner | Queue a Website Agent redesign task |
| POST | `/api/v1/businesses/{business_id}/website/versions/{version_id}/propose` | owner | Re-propose a draft (creates `publish_website` approval) |
| POST / DELETE | `/api/v1/businesses/{business_id}/website/domains[/{domain_id}]` | owner | Request a domain (`attach_domain` approval) / remove it |
| GET / POST | `/api/v1/businesses/{business_id}/website/domains/{domain_id}/dns` & `/check` | owner | DNS instructions / read-only DNS + HTTPS check |
| GET | `/s/{business_slug}/...` and custom domains | public | Business website, product pages, checkout, sitemap, robots, downloads |

---

## Known limitations and security notes

* **Token verification** uses either Supabase's legacy HS256 secret
  (`AUTH_JWT_SECRET`) or the project's JWKS (`AUTH_JWKS_URL`).
* **Single owner.** Owner identity is one configured UUID. Multi-user roles
  are out of scope.
* **Database role for production RLS.** PostgreSQL RLS is enabled and forced
  on all business tables and `audit_logs`, and verified under a non-superuser
  `NOBYPASSRLS` role in tests (including the full buyer flow under the exact
  grants in `deploy/supabase_setup.sql`). In production the API and worker
  connect as `solo_app`; only migrations use `MIGRATION_DATABASE_URL`, and
  `python -m app.cli.preflight` fails if the app role can bypass RLS.
* **The dev token helper** can only run with `APP_ENV=development`, and only
  creates tokens signed with your own local secret. Owner tokens in
  production come from Supabase Auth.
* **No rate limiting or CORS configuration** yet. The public surface is the
  storefront, checkout, Stripe webhook and token-protected download routes;
  owner routes all require the owner JWT. Put Cloudflare (or similar) in front
  if you expect abusive traffic.
* **One storefront currency per listing**; Stripe Tax and discount codes are
  not configured.
* **Migrations run when the container starts.** This is fine for a single
  instance. With multiple replicas, run migrations as a separate release step.
* **Dependencies use version ranges.** Pin exact versions (for example with
  `pip freeze` or `pip-tools`) before the first production deploy.
