# Operations guide

The detailed reference for running, configuring and testing the platform. For an overview and a quick start, see the
[README](../README.md); for how it works and why, see [architecture.md](architecture.md). Commands run from the
repository root unless they start with `cd`.

**Contents**

- [Layout](#layout) · [Prerequisites](#prerequisites)
- [Run locally](#run-locally): [API tokens](#api-tokens-authentication) ·
  [dashboard](#dashboard-web-ui) · [demo](#demo-self-healing-loop-prometheus--alertmanager--core-api) ·
  [AI processing](#ai-processing-with-deepseek-or-gemini-opt-in) · [AI usage and cost](#ai-usage-tokens-and-cost) ·
  [remediation proposals](#remediation-proposals-human-approval) · [remediation execution](#remediation-execution) ·
  [health](#health-semantics)
- [Endpoints](#endpoints) · [Event flow](#event-flow-transactional-outbox) · [Python worker](#python-worker-consumer)
- [Test](#test) · [CI](#ci)

## Overview

Current slice:

```text
POST incident -> PostgreSQL (incident + outbox row, one transaction)
              -> OutboxPublisher -> Redis Stream "incident.created"
              -> consumer group "incident-investigators" -> Python ai-agent-worker
                   PROCESSOR_MODE=placeholder (default): deterministic rules, no external call
                   PROCESSOR_MODE=gemini: sanitized context -> LiteLLM gateway -> Gemini -> validated JSON
              -> PostgreSQL "investigations" (INSERT, then XACK)
              -> GET /api/v1/incidents/{id}/investigation
```

Architecture: see [`architecture.md`](architecture.md).

## Layout

```text
apps/core-api/            Spring Boot + Maven core API (Flyway migrations V1..V11 in src/main/resources/db/migration)
apps/ai-agent-worker/     Python Redis Streams consumers: investigations, remediation execution and recovery verification (see its README)
apps/dashboard/           Web dashboard: React + Vite + TypeScript, served by nginx (see "Dashboard")
apps/checkout-demo/       Fake checkout service with metrics and chaos switches: the demo alert source (see its README)
infra/docker-compose.yml  Local PostgreSQL and Redis; core-api + ai-agent-worker under profile "worker";
                          LiteLLM gateway under profile "ai"; core-api + dashboard under profile "ui";
                          core-api + checkout-demo + Prometheus + Alertmanager under profile "demo"
infra/prometheus/         Prometheus config, alert rules (rules/) and their promtool unit tests (tests/)
infra/alertmanager/       Alertmanager config: one webhook receiver, core-api
infra/secrets/            Local secret files, git-ignored except its README (the Alertmanager INGEST token, the checkout-demo restart token)
infra/litellm/config.yaml LiteLLM gateway config (routes gemini/*; secrets come from the environment)
infra/.env.example        Environment variables shared by Compose and core-api (placeholders only, no secrets)
.github/workflows/ci.yml  CI: Compose validation, Java and Python tests, dashboard and Prometheus/Alertmanager checks (see "CI")
```

## Prerequisites

- JDK 25, Maven 3.9+
- Python 3.12+ (for the worker)
- Node.js 22.13+ or 24+ (for dashboard development only; CI and the Docker build use the latest LTS)
- Docker (for local PostgreSQL/Redis and for the Testcontainers integration tests)

## Run locally

Full stack in Docker (PostgreSQL, Redis, core-api, ai-agent-worker):

```sh
docker compose -f infra/docker-compose.yml --profile worker up -d --build --wait
curl localhost:8080/actuator/health/readiness
```

Startup order is enforced by healthchecks: PostgreSQL healthy (Redis started) → core-api starts, Flyway
applies V1..V11, `/actuator/health/readiness` is `UP` → ai-agent-worker starts and becomes healthy. `--wait`
returns once all four are healthy. No manual core-api run is needed.

Infrastructure only, with core-api from your IDE or Maven (the default `up`, without a profile, still
starts only PostgreSQL and Redis):

```sh
docker compose -f infra/docker-compose.yml up -d --wait   # PostgreSQL 17 on :5432, Redis 8 on :6379
cd apps/core-api
mvn spring-boot:run                                       # API on http://localhost:8080
```

Do not run both: the core-api container and a local `mvn spring-boot:run` both use host port 8080
(change the container's with `CORE_API_PORT`).

Configuration comes from environment variables, with defaults matching `infra/.env.example`:

| Variable | Default | Used by |
|----------|---------|---------|
| `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | `localhost`, `5432`, `incident_platform`, `incident`, `incident` | Compose, core-api, ai-agent-worker |
| `REDIS_HOST`, `REDIS_PORT` | `localhost`, `6379` | Compose (port), core-api |
| `SERVER_PORT` | `8080` | core-api (local run; the container always listens on 8080) |
| `CORE_API_PORT` | `8080` | Compose: host port of the core-api container |
| `OUTBOX_PUBLISHER_ENABLED` | `true` | core-api: turns the outbox poller on or off |
| `OUTBOX_POLL_INTERVAL` | `PT1S` | core-api: delay between publisher runs (ISO-8601) |
| `OUTBOX_BATCH_SIZE` | `100` | core-api: max rows per publisher run |
| `DB_CONNECTION_TIMEOUT_MS` | `3000` | core-api: max wait for a PostgreSQL connection (Hikari); keeps requests and the readiness probe from hanging while PostgreSQL is down |

**Ports and passwords.** Every published port, in every profile, is bound to 127.0.0.1 only, so nothing is reachable
from other machines; CI checks this. Two settings rely on it:

- **PostgreSQL** has a default password (`incident`) that is meant for local use only. Change `POSTGRES_PASSWORD`
  anywhere outside this demo. The variable only takes effect when the volume is created; for an existing database,
  change the password in PostgreSQL first (`ALTER ROLE incident PASSWORD ...`), then in `infra/.env`.
- **Redis** has no password. That is safe only because it is not exposed. Add authentication before you publish it.

To override the variables for Compose, copy `infra/.env.example` to `infra/.env`; export the same variables
for core-api. Flyway applies the migrations on startup and Hibernate only validates the schema.

Redis runs with append-only persistence (`redis-data` volume), so stream entries survive restarts.
All services use `restart: unless-stopped`: after a reboot or a Docker Desktop restart, PostgreSQL,
Redis (and core-api, worker, LiteLLM when their profiles were up) start again on their own; a container
stopped explicitly with `docker compose stop` stays stopped.

### API tokens (authentication)

Every `/api/v1` request needs `Authorization: Bearer <token>`. Only the health endpoints are public. A
token belongs to one user, and the user's role decides what the token may do:

| Role | May |
|------|-----|
| `VIEWER` | read: every `GET /api/v1/**` |
| `APPROVER` | what VIEWER may, plus approve / reject remediation proposals |
| `ADMIN` | what APPROVER may, plus create incidents and see `/actuator/health` components |
| `INGEST` | only `POST /api/v1/incidents`, `POST /api/v1/alerts/alertmanager` and `GET /api/v1/me` (for alert sources); it cannot read incidents |

Without a valid token the API answers 401 (`WWW-Authenticate: Bearer`). It gives the same answer for an
unknown, revoked or expired token and for an inactive user. A valid token without the role answers 403.
Both are `application/problem+json`, like the other errors. Anything outside this matrix is denied.
Sessions, cookies, CSRF and form login are all off: every request carries its token.

Tokens are managed by a CLI built into the core-api jar. It runs Flyway first and starts no web server.
With Compose (rebuild the image first if it predates this feature: `docker compose -f
infra/docker-compose.yml --profile worker build core-api`):

```sh
docker compose -f infra/docker-compose.yml --profile worker run --rm core-api create-token --user firman --role ADMIN --name laptop --expires-days 90
docker compose -f infra/docker-compose.yml --profile worker run --rm core-api list-tokens
docker compose -f infra/docker-compose.yml --profile worker run --rm core-api revoke-token --prefix ipt_AbC1
```

Without Docker, after `mvn -B -DskipTests package` and with the `POSTGRES_*` variables set:
`java -jar target/core-api-0.1.0-SNAPSHOT.jar create-token --user firman --role ADMIN --name laptop`.

- `create-token` prints the token **once**, on the first line of its output. Store it right away: it cannot
  be shown again. A token is `ipt_` + 32 random bytes (base64url, 47 characters). The database keeps only
  its SHA-256 and its first 8 characters (the prefix, e.g. `ipt_AbC1`), which is how list and revoke refer
  to it. The user is created on first use with `--role`. For an existing user `--role` may be omitted, and
  if given it must match (a token never changes a role). Without `--expires-days` (1..3650) the token
  never expires.
- `list-tokens` shows the prefix, user, role, name and the created / expires / revoked / last-used times.
  It never shows the token or its hash.
- `revoke-token --prefix` revokes the one active token with that prefix; the next request with it gets 401.
- Each create and revoke writes an `audit_logs` row: entity `API_TOKEN`, actor `cli`, prefix but no token.
- Exit codes: 0 done, 1 refused (unknown prefix, role mismatch, inactive user, ...), 2 usage error.

`last_used_at` is updated at most once per minute per token, not on every request. Neither the token nor
the `Authorization` header is ever logged. There is no OAuth / Keycloak yet: the upgrade path is
described in [architecture.md](architecture.md#authentication-and-authorization).

```sh
TOKEN=ipt_...   # from create-token
curl -H "Authorization: Bearer $TOKEN" localhost:8080/api/v1/incidents/<incident-id>
```

```powershell
$headers = @{ Authorization = 'Bearer ipt_...' }   # from create-token
Invoke-RestMethod 'http://localhost:8080/api/v1/incidents/<incident-id>' -Headers $headers
```

The examples below assume `TOKEN` (curl) or `$headers` (PowerShell) is set this way.

### Dashboard (web UI)

`apps/dashboard` is a small React + Vite + TypeScript app (strict mode, no UI library). It shows:

- **Incidents**: a table with severity and investigation filters, "Load more" pagination and a badge with
  the pending proposals. It refreshes every 15 s while the tab is visible.
- **Incident detail**:
  - the incident and its investigation (summary, root cause, confidence, recommended actions, processor);
  - the remediation proposals with risk and status, and the execution result of approved ones;
  - the audit-log timeline.
- **Approve / reject**: only shown for APPROVER and ADMIN tokens. Each decision has a confirmation step.
  A reason is required to reject and to approve a HIGH-risk action. After an approval the page follows the
  execution until it succeeds or fails (at most 90 s). A successful restart also shows its recovery badge
  (PENDING, RECOVERED or NOT_RECOVERED), polled every 5 s until it is final.
- **AI cost**: the `/api/v1/ai-usage/summary` figures for the last 24 hours, 7 days or 31 days.

Run it with Docker (profile `ui` starts PostgreSQL, Redis, core-api and the dashboard; add `--profile worker`
for investigations and executions):

```sh
docker compose -f infra/docker-compose.yml --profile ui --profile worker up -d --build --wait
# then open http://localhost:3000 (bound to 127.0.0.1 only; change the port with DASHBOARD_PORT)
```

**Sign in** with an API token from `create-token` (see [API tokens](#api-tokens-authentication)).
VIEWER tokens can read everything; APPROVER or ADMIN tokens also see the approve / reject buttons. An
INGEST token can sign in but cannot read incidents.

> **Keep the token off the screen.** Do not print it (`Write-Host`, `echo`, or a bare `$token` line).
> In PowerShell, copy it to the clipboard, paste it into the login field, then overwrite the clipboard:
>
> ```powershell
> Set-Clipboard -Value $token   # paste into "API token" and sign in
> Set-Clipboard -Value " "      # clear it (PowerShell 5.1 refuses an empty string)
> ```
>
> If the token was shown anywhere (terminal, screen share, screenshot, chat), revoke it right away with
> `revoke-token` and create a new one with `create-token`.

The dashboard checks the token with `GET /api/v1/me`. It keeps the token in `sessionStorage` for that tab
only: never in the URL, `localStorage`, a cookie or the console. "Sign out" removes it, and any 401 removes
it and returns to the login page.

Every text from the API is rendered as plain text. Titles, summaries and payloads come from alert sources
and AI models, so the app never uses `dangerouslySetInnerHTML`; a lint rule forbids it.

The container is nginx running as a non-root user. It serves the static build and proxies `/api/` to
`core-api:8080`, so the API is on the same origin and no CORS is needed. Unknown paths fall back to
`index.html`. It sends a strict Content-Security-Policy (`'self'` only, no inline scripts or styles),
`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` and `X-Frame-Options: DENY`. Its access
log holds method, path, status and timing only: no headers, no query string.

nginx looks up the address of core-api again at most every 10 s (Docker's DNS), so the dashboard keeps working when
core-api is recreated with a new address. While core-api is down, `/api/` answers 502 or 504, and the dashboard stays
healthy: its healthcheck (`/healthz`) covers nginx only.

Development without Docker (core-api on `localhost:8080`; Vite proxies `/api` to it):

```sh
cd apps/dashboard
npm ci
npm run dev        # http://localhost:5173
npm run lint && npm run typecheck && npm test && npm run build
```

The npm scripts call each tool with `node node_modules/<tool>/...` instead of the `node_modules/.bin`
shims. On Windows, npm runs scripts through `cmd.exe`, and the shims break on a project path that
contains `&` (like this repository's folder name).

### Demo: self-healing loop (Prometheus + Alertmanager → core-api)

A real alert source for the platform (Task 008). `checkout-demo` is a fake checkout service with metrics and
chaos switches. Prometheus scrapes it every 5 s and evaluates three rules every 15 s. Alertmanager sends the alerts
to core-api's webhook with an INGEST token. core-api turns each **alert episode** (fingerprint + `startsAt`) into
one incident, through the same path as `POST /api/v1/incidents`. From there the usual flow runs: AI investigation,
proposals and approval in the dashboard. By default the execution is **simulated** and touches nothing. With
`REMEDIATION_EXECUTOR=hybrid` an approved `RESTART_SERVICE` really restarts checkout-demo, and the platform checks
whether the alert resolved afterwards (Task 009):

`chaos → alert → incident → approve RESTART_SERVICE → container restart → alert resolved → RECOVERED`

```text
checkout-demo --/metrics (5 s)--> Prometheus --rules (15 s)--> Alertmanager --webhook + INGEST token-->
  core-api POST /api/v1/alerts/alertmanager --> incident + incident.created --> worker --> dashboard
                                        Prometheus <--metric snapshot (GET)--'
```

| Alert | Condition | Severity → incident |
|-------|-----------|---------------------|
| `CheckoutDemoHighErrorRate` | more than 20 % of checkouts fail over 1 minute, for 1 minute | `critical` → CRITICAL |
| `CheckoutDemoHighLatency` | p95 checkout latency above 1 s over 1 minute, for 1 minute | `warning` → MEDIUM |
| `CheckoutDemoDown` | Prometheus cannot scrape checkout-demo (`up == 0`) for 30 s | `critical` → CRITICAL |

1. **Start the databases and create the token file.** The file comes first: Docker Desktop turns a missing
   bind-mount file into an empty directory. Follow [infra/secrets/README.md](../infra/secrets/README.md). In short
   (PowerShell, nothing is printed):

   ```powershell
   docker compose -f infra/docker-compose.yml up -d --wait
   $t = (docker compose -f infra/docker-compose.yml --profile demo run --rm core-api create-token --user alertmanager --name alertmanager --expires-days 90 2>$null)[0]
   Set-Content -NoNewline -Path infra/secrets/alertmanager-ingest-token -Value $t
   Remove-Variable t
   ```

   The user `alertmanager` keeps its role. If it does not exist yet, add `--role INGEST`.

   **For the real restart, also create the restart token**: a random value shared by the worker and checkout-demo
   (it is not an API token). Nothing is printed:

   ```powershell
   $b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
   Set-Content -NoNewline -Path infra/secrets/checkout-demo-restart-token -Value ([Convert]::ToBase64String($b))
   Remove-Variable b
   ```

   and enable hybrid mode in `infra/.env` (git-ignored):

   ```sh
   REMEDIATION_EXECUTOR=hybrid
   REMEDIATION_RESTART_TARGETS=checkout-demo=http://checkout-demo:8090
   ```

   Create this file **before `up`** too, also when you only start the `worker` profile. If it is missing, Docker
   creates an empty *directory* with its name. Everything then still runs, but the admin endpoints answer 503 and a
   real restart fails with "restart token file is missing, empty or unusable". To repair it, stop the two services,
   remove the empty directory, create the file, and recreate the containers:

   ```powershell
   docker compose -f infra/docker-compose.yml --profile worker --profile demo rm -sf checkout-demo ai-agent-worker
   Remove-Item infra/secrets/checkout-demo-restart-token   # only the empty directory
   ```

2. **Start the stack.** `demo` brings core-api, checkout-demo, Prometheus and Alertmanager; `worker` the AI
   investigation and execution; `ui` the dashboard. Add `--profile ai` for DeepSeek or Gemini through LiteLLM:

   ```sh
   docker compose -f infra/docker-compose.yml --profile worker --profile ui --profile demo up -d --build --wait
   ```

   Every port is on 127.0.0.1: checkout-demo 8090, Prometheus 9090, Alertmanager 9093, dashboard 3000
   (`CHECKOUT_DEMO_PORT`, `PROMETHEUS_PORT`, `ALERTMANAGER_PORT`, `DASHBOARD_PORT`).

3. **Cause a problem.** Make half of the checkouts fail with database timeouts (the built-in traffic runs 5 checkouts
   per second):

   ```powershell
   Invoke-RestMethod -Method Post http://127.0.0.1:8090/chaos/errors -ContentType 'application/json' -Body '{"rate": 0.5, "errorType": "db_timeout"}'
   ```

   ```sh
   curl -X POST 127.0.0.1:8090/chaos/errors -H 'Content-Type: application/json' -d '{"rate": 0.5, "errorType": "db_timeout"}'
   ```

   `errorType` is `db_timeout`, `payment_gateway_error`, `inventory_unavailable` or `internal_bug` (the default). It
   only changes the label `error_type` of `checkout_requests_total`: the material for the AI's root cause in step 5.

   Other switches: `/chaos/latency` `{"ms": 1500}` (→ `CheckoutDemoHighLatency`) and `/chaos/unhealthy`
   `{"enabled": true}` (`/healthz` answers 503). For `CheckoutDemoDown`, stop the target:
   `docker compose -f infra/docker-compose.yml --profile demo stop checkout-demo`. Current switches:
   `GET http://127.0.0.1:8090/chaos`.

4. **Watch the alert.**
   - http://127.0.0.1:9090/alerts: Prometheus shows the alert *pending*, then *firing* after about 1–1.5 min.
   - http://127.0.0.1:9093: Alertmanager holds the group for `group_wait` (10 s), then sends it.
   - core-api logs one line per webhook with the counts:
     `docker compose -f infra/docker-compose.yml --profile demo logs core-api | Select-String Alertmanager`.

5. **See the incident** in the dashboard (http://127.0.0.1:3000; sign in with a VIEWER, APPROVER or ADMIN token,
   not the INGEST one).
   - The incident has source `alertmanager`, service `checkout-demo`, severity CRITICAL and the alert's summary as
     title. Its detail page shows the line "Alert CheckoutDemoHighErrorRate: FIRING".
   - The worker investigates it and proposes actions. The AI also gets the alert's `description` and `runbook`
     annotations (sanitized); the runbook names the restart as the known remediation.
   - With `PROCESSOR_MODE=ai` the worker first reads a metric snapshot from Prometheus. The section **Evidence** shows
     what the AI received: request rate, error ratio and p95 latency (now, min, max, last over 15 minutes) and the top
     error types, here `db_timeout`. Compare it with the **root cause**, which should name the metrics it rests on. No
     Evidence section means that no snapshot was used (placeholder, or Prometheus did not answer; see the worker log).
   - Alertmanager repeats the notification every `group_interval` (30 s) while the alert fires. core-api only
     updates `last_seen_at` and creates **no** second incident.

6. **Approve `RESTART_SERVICE`** (APPROVER or ADMIN token; needs `PROCESSOR_MODE=ai`, the placeholder proposes
   nothing). In hybrid mode:
   - The worker calls `POST /admin/restart` of checkout-demo. The process answers 202 and exits with code 75, and
     Docker's restart policy starts the container again. The chaos state lives only in memory, so it is gone.
   - The execution becomes SUCCEEDED (`http-restart-v1`) once a **new** `bootId` answers healthy, with
     `previousBootId`, `newBootId` and `downtimeMs`. `curl 127.0.0.1:8090/healthz` shows the new `bootId`.
   - The recovery badge is **PENDING**. About one to two minutes later the alert resolves and the badge turns
     **RECOVERED** (audit `REMEDIATION_VERIFIED`). If the alert does not resolve within
     `REMEDIATION_VERIFY_TIMEOUT_S` (300 s), it is **NOT_RECOVERED** (audit `REMEDIATION_NOT_RECOVERED`): escalate.
   - A second restart within `REMEDIATION_RESTART_COOLDOWN_S` (300 s) is refused: FAILED "restart cooldown active".
   - In simulated mode nothing restarts, so the alert keeps firing and the badge ends as NOT_RECOVERED, unless you
     reset the switches yourself.

7. **What happens when the alert resolves**, after the restart or after
   `POST http://127.0.0.1:8090/chaos/reset`:
   - core-api marks the episode RESOLVED, with `resolvedAt` = the alert's `endsAt`, and writes one `ALERT_RESOLVED`
     audit row with the token's user as actor.
   - The detail page then shows "RESOLVED" and the audit timeline shows the row.
   - The incident itself stays open: resolving it is a human or later-task decision.
   - A new failure later is a new episode (new `startsAt`), so it creates a new incident.

Stop the demo with `docker compose -f infra/docker-compose.yml --profile worker --profile ui --profile demo down`.
This keeps the volumes, including Prometheus' 2 days of data. If no incident appears while Alertmanager shows the
alert, check the token: see the symptom table in [infra/secrets/README.md](../infra/secrets/README.md).

### AI processing with DeepSeek or Gemini (opt-in)

The worker defaults to `PROCESSOR_MODE=placeholder` (deterministic, no external call). To let an LLM
investigate, run the LiteLLM gateway (profile `ai`), switch the worker to `ai` and pick the provider
with `AI_PROVIDER` (`deepseek` or `gemini`; `PROCESSOR_MODE=gemini` is still accepted as an alias of
`ai`). The secrets go in `infra/.env` (git-ignored) or the shell, **never in a tracked file**:

```sh
# infra/.env  (copy infra/.env.example; this file is ignored by git)
PROCESSOR_MODE=ai
AI_PROVIDER=deepseek
DEEPSEEK_MODEL=deepseek-flash               # sent as deepseek/deepseek-flash
DEEPSEEK_API_KEY=<your DeepSeek API key>    # only the LiteLLM container receives it
LITELLM_MASTER_KEY=sk-<random string>       # the worker authenticates to the gateway with this
# Gemini instead: AI_PROVIDER=gemini, GEMINI_MODEL=<model id>, GEMINI_API_KEY=<your Gemini API key>

docker compose -f infra/docker-compose.yml --profile worker --profile ai up -d --build --wait
```

| Variable | Default | Meaning |
|----------|---------|---------|
| `PROCESSOR_MODE` | `placeholder` | `placeholder` or `ai` (documented values). The old value `gemini` is still accepted as an alias of `ai`; it is normalized, so the worker logs `mode=ai provider=<AI_PROVIDER>` plus a hint to switch to `ai` |
| `AI_PROVIDER` | `gemini` | `deepseek` or `gemini`: which provider the worker asks through LiteLLM |
| `DEEPSEEK_MODEL` | – (required for `deepseek`) | DeepSeek model ID; the worker sends `deepseek/<DEEPSEEK_MODEL>` |
| `DEEPSEEK_API_KEY` | – | DeepSeek API key, passed **only** to the LiteLLM container |
| `GEMINI_MODEL` | – (required for `gemini`) | Gemini model ID; the worker sends `gemini/<GEMINI_MODEL>` to LiteLLM |
| `GEMINI_API_KEY` | – | Gemini API key, passed **only** to the LiteLLM container |
| `LITELLM_BASE_URL` | `http://litellm:4000` in Compose, `http://localhost:4000` for a host-run worker | Gateway URL |
| `LITELLM_MASTER_KEY` | – (required for `ai` and for the gateway) | Gateway key; the gateway refuses to start without it |
| `LITELLM_PORT` | `4000` | Host port of the gateway, bound to `127.0.0.1` only |
| `AI_REQUEST_TIMEOUT_S` | `30` | Timeout of one LLM request (must stay below the worker's 60 s lock TTL) |
| `AI_FALLBACK` | `none` | `none`: while LiteLLM/Gemini is unavailable, entries stay pending and are retried. `placeholder`: the deterministic processor answers instead |
| `AI_RETRY_BASE_DELAY_S` | `30` | AI cooldown after the first transient failure (429, 503, timeout, connection error): no request to LiteLLM until it ends |
| `AI_RETRY_MAX_DELAY_S` | `1800` | Cap of the cooldown, which doubles per consecutive failure; also caps `Retry-After` / Gemini `retryDelay` |
| `AI_RETRY_JITTER_S` | `5` | Random spread so several workers do not retry at the same moment |
| `METRICS_ENRICHMENT_ENABLED` | `true` in Compose, `false` for a host-run worker | Read a metric snapshot from Prometheus before the AI investigates an Alertmanager incident. Set `false` when you run no Prometheus (profile `demo`) |
| `PROMETHEUS_URL` | `http://prometheus:9090` | Where the snapshot comes from (`http://localhost:9090` for a host-run worker). No credentials, path or query |

What leaves the worker: only an allowlisted, redacted context (`source`, `serviceName`, `severity`,
`title`, `alertname`, error type, a log excerpt of the first 20 + last 20 lines, at most 3000
characters; the whole context at most 4000 characters). `rawPayload` is never sent whole (and a payload
over 1 MiB contributes no log at all); credentials, tokens, keys, private-key blocks, e-mail addresses,
phone/card/ID numbers and IP addresses are replaced by markers. Truncation is deterministic and the
context lists which fields were cut.

For an Alertmanager incident of `checkout-demo` the worker also sends a **metric snapshot** (at most 1500 characters):
aggregated numbers, error type names and the time window. It comes from four fixed Prometheus queries; nothing from the
incident becomes part of a query. It goes through the same sanitizer, and the same snapshot is stored with the
investigation (`evidence`). If Prometheus does not answer within 3 seconds in total, the worker logs a warning and
investigates without it. Details: [`architecture.md`](architecture.md#metric-evidence-prometheus).

AI safety: incident content is treated as untrusted data. Prompt-injection phrases and chat-role tags
are replaced by `[FILTERED]`; the system prompt is static (no incident data, keys or internal details);
the data goes inside one `<incident_data>` block (metrics in their own `<metric_evidence>` block) whose delimiters
cannot be forged from the data. The model must answer with JSON (`summary`, `rootCause`, `confidence` 0–1, `recommendedActions` (strings),
`priority` P1–P4, `category`), validated strictly (extra or duplicate keys, prose around a code fence,
or an echoed system prompt are rejected) before anything is stored. Invalid output is never stored as
`COMPLETED`. Prompts and answers are never logged. Details:
[`architecture.md`](architecture.md#ai-safety).

Worker retry settings in Compose: `WORKER_MAX_DELIVERY_ATTEMPTS` (default 5) and
`WORKER_CLAIM_MIN_IDLE_MS` (default 30000, the wait before a failed entry is retried). With the
defaults, a poison event is dead-lettered after about 2 minutes.

Inspect dead-lettered events:

```sh
docker compose -f infra/docker-compose.yml exec redis redis-cli XRANGE incident.created.dead-letter - +
```

### AI usage, tokens and cost

Every request the worker sends to LiteLLM, successful or not, is stored as one row in `ai_usage`
(Flyway V4). A row holds provider, model, outcome (`SUCCESS`, `INVALID_OUTPUT`, `HTTP_ERROR`, `TIMEOUT`),
HTTP status, prompt / cached / completion / total tokens from the gateway's `usage` object (NULL when it
sends none), latency, and an estimated cost. No row is written during an AI cooldown (no request is sent)
or by the placeholder. The row holds no prompt, answer, payload or key. Writing it is best effort: a
failure (for example V4 not applied yet) only logs a rate-limited WARNING and never changes the
investigation, the acknowledgement or the retry count.

Prices are not hard-coded in the code. Set them in `infra/.env` from the provider's pricing page (USD
per million tokens); left empty, `estimated_cost_usd` stays NULL. `infra/.env.example` ships the
deepseek-flash **peak** prices (input 0.3, cached input 0.006, output 1.2), so the estimate is an upper
bound; off-peak prices are 0.15 / 0.003 / 0.6. Prices are not secrets, but check the pricing page before
relying on them:

| Variable | Meaning |
|----------|---------|
| `AI_PRICE_INPUT_PER_MTOK_USD` | Input (prompt) tokens, cache miss |
| `AI_PRICE_CACHED_INPUT_PER_MTOK_USD` | Input tokens served from the provider's cache (empty: priced as normal input) |
| `AI_PRICE_OUTPUT_PER_MTOK_USD` | Output (completion) tokens |

```sh
curl -H "Authorization: Bearer $TOKEN" 'localhost:8080/api/v1/ai-usage/summary'          # last 24 hours
curl -H "Authorization: Bearer $TOKEN" 'localhost:8080/api/v1/ai-usage/summary?from=2026-12-01T00:00:00Z&to=2026-12-08T00:00:00Z'
```

The summary returns total requests, requests per outcome, token sums, average and p95 latency, the total
estimated cost (and how many requests it covers), and the same figures per provider/model.

### Remediation proposals (human approval)

With the AI processor, the model may add up to 3 `proposedActions` to its answer. Only actions from the
catalog (allowlist) are kept. A person approves or rejects each proposal; an approved proposal is then run
by the worker's executor (see [Remediation execution](#remediation-execution)).
The executor is **simulated** by default. The only real action in this repository is the opt-in restart of
allowlisted services through their own admin endpoint.

| Action | Risk | Parameters (all required, nothing else allowed) |
|--------|------|------------------------------------------------|
| `RESTART_SERVICE` | MEDIUM | `targetService` |
| `SCALE_UP` | MEDIUM | `targetService`, `replicas` (integer 1..10) |
| `ROLLBACK_DEPLOYMENT` | HIGH | `targetService` |
| `CLEAR_CACHE` | LOW | `targetService` |
| `NOTIFY_ONCALL` | LOW | `targetService` |

`targetService` must equal the incident's `serviceName`. The risk comes from the catalog, never from the
model. An item outside the catalog or with invalid parameters is dropped and logged (the rule only, no
model text); the investigation is still `COMPLETED`. The placeholder processor never proposes anything.
The catalog exists twice in code, `RemediationAction.java` (core-api) and `agent_worker/remediation.py`
(worker); a worker test compares both with each other and with the V5 CHECK constraints.

Proposals are stored in `remediation_proposals` (Flyway V5) in the same transaction as their
investigation, with one `audit_logs` row each (actor `ai-agent-worker`). They expire after
`REMEDIATION_PROPOSAL_TTL_HOURS` (default 24, worker setting).

```sh
curl -H "Authorization: Bearer $TOKEN" localhost:8080/api/v1/incidents/<incident-id>/remediations
curl -X POST -H "Authorization: Bearer $TOKEN" localhost:8080/api/v1/remediations/<proposal-id>/approve      # HIGH risk: send {"reason": ...} as well
curl -X POST -H "Authorization: Bearer $TOKEN" localhost:8080/api/v1/remediations/<proposal-id>/reject -H 'Content-Type: application/json' -d '{"reason": "Restart would drop in-flight payments"}'
curl -H "Authorization: Bearer $TOKEN" localhost:8080/api/v1/incidents/<incident-id>/audit-log
```

Rules: only a `PROPOSED` proposal can be decided, once (conditional `UPDATE ... WHERE status =
'PROPOSED'`: of two concurrent approvals one gets 200, the other 409). Past `expires_at` a proposal is
reported as `EXPIRED` and approving or rejecting it answers 409 (the first such attempt also marks it
`EXPIRED` in the table, with an audit row by `core-api`). Deciding needs an `APPROVER` or `ADMIN` token.
The actor (`decidedBy`, audit `actor`) is the token's user. A body that still sends `actor` gets 400 `actor
is derived from the API token; remove it from the request body`. The body (`{"reason": ...}`) is optional;
`reason` is required to reject and to approve a HIGH-risk action (400 otherwise). The status change and its audit row are
written in one transaction; `audit_logs` is append-only (a trigger refuses UPDATE and DELETE).

The approval rule is still role-based only: any APPROVER may approve any risk level. Per-risk policies
(for example, a second approver for HIGH) must come before any HIGH-risk action is
executed for real; the real restart (`RESTART_SERVICE`) is MEDIUM.

### Remediation execution

Approving a proposal also writes a `remediation.approved` event to the outbox, in the same transaction as
the status change and its audit row. The outbox publisher sends it to its own Redis stream,
`remediation.approved` (the stream key is the event type, so `incident.created` is unchanged). Reject and
expiry write no event. The worker consumes the stream with the consumer group `remediation-executors`:

1. It checks the event against PostgreSQL under the proposal's row lock. The proposal must still be
   `APPROVED`, its parameters must pass the catalog (`targetService` = the incident's `serviceName`), and
   the event must match the stored proposal. If not, it writes an `EXECUTION_REFUSED` audit row and sends
   the event to `remediation.approved.dead-letter`. Nothing is executed.
2. **Claim before execution:** in one transaction it inserts a `RUNNING` row in `remediation_executions`
   (Flyway V6, `UNIQUE(proposal_id)`) and an `EXECUTION_STARTED` audit row.
3. It runs the executor, then sets `SUCCEEDED` (with `result`) or `FAILED` (with `error`) and writes the
   `EXECUTION_SUCCEEDED` / `EXECUTION_FAILED` audit row in one transaction. Then it acknowledges the event
   (`XACK`).

Each proposal is executed at most once. A duplicate event for a proposal whose execution is `SUCCEEDED` or
`FAILED` is only acknowledged. A `RUNNING` row left by a worker that died mid-execution becomes `FAILED`
with `interrupted; manual review required` (audit `EXECUTION_FAILED`); the action is **not** run again.
Redis/PostgreSQL outages leave the event pending without calling the executor. Audit actor:
`remediation-executor`.

| Setting | Default | Notes |
|---------|---------|-------|
| `REMEDIATION_EXECUTOR` | `simulated` | `simulated` or `hybrid`; anything else stops the worker at startup with a clear message (exit 2) |
| `REMEDIATION_RESTART_TARGETS` | empty | Allowlist for `hybrid`: `serviceName=http://<compose service>:<port>`, comma-separated. Only plain http(s) URLs of a Compose service name; IP addresses, `localhost`, names with a dot, paths and credentials stop the startup |
| `REMEDIATION_RESTART_TIMEOUT_S` | `60` | Until the new process must be healthy (1..600) |
| `REMEDIATION_RESTART_COOLDOWN_S` | `300` | Minimum time between two real restarts of one service (1..86400) |
| `REMEDIATION_VERIFY_TIMEOUT_S` | `300` | Until the incident's alert must resolve after a successful restart (1..86400) |
| `SIMULATED_EXECUTOR_FAIL_ACTIONS` | empty | Comma-separated actionTypes that fail on purpose (demo of `FAILED`), e.g. `SCALE_UP,CLEAR_CACHE` |

The simulated executor (`simulated-v1`) returns a deterministic result per action, e.g.
`ROLLBACK_DEPLOYMENT` → `{"simulated": true, "actionType": "ROLLBACK_DEPLOYMENT", "targetService":
"checkout", "rolledBackTo": "previous"}`.

**Hybrid mode.** `RESTART_SERVICE` of an allowlisted service runs `HttpRestartExecutor` (`http-restart-v1`); every
other action and service stays simulated. It reads the old `bootId` (`GET /admin/info`), requests the restart
(`POST /admin/restart`, bearer token from a file) and polls `/healthz` until a new `bootId` is healthy. Result:
`{"restarted": true, "targetService", "previousBootId", "newBootId", "downtimeMs"}` (downtime as the worker saw it).
Any refusal (401, 409), timeout or connection error is a FAILED execution. There is **no automatic retry**. The
cooldown is read from `remediation_executions`, so it survives worker restarts and holds between several workers.

There is no access to the Docker socket, no `subprocess` and no Docker or Kubernetes client anywhere; a static test
enforces it and allows `httpx` only in the restart executor, the LiteLLM client and the metrics enricher. Why, and what a production setup
would use instead: [architecture.md](architecture.md), "Real restart without the Docker socket".

**Recovery verification.** Every successful `RESTART_SERVICE` (real or simulated) gets a row in
`remediation_verifications` (V10): `PENDING` when the incident came from an alert, else `NOT_APPLICABLE`. The worker
checks every 15 s whether the alert resolved before the deadline: `RECOVERED` or `NOT_RECOVERED`. The execution
endpoint returns it as `verification`.

```sh
curl -H "Authorization: Bearer $TOKEN" localhost:8080/api/v1/remediations/<proposal-id>/execution  # 404 until the worker stored one
curl -H "Authorization: Bearer $TOKEN" localhost:8080/api/v1/incidents/<incident-id>/audit-log     # ... APPROVED, EXECUTION_STARTED, EXECUTION_SUCCEEDED, REMEDIATION_VERIFIED
```

The same flow in Windows PowerShell 5.1. There, `Invoke-RestMethod` returns a JSON **array** as one object,
so pipe list responses (remediations, audit log) through `ForEach-Object { $_ }` to get one row per item:

```powershell
$api = 'http://localhost:8080/api/v1'
$headers = @{ Authorization = 'Bearer ipt_...' }   # an APPROVER or ADMIN token, from create-token
Invoke-RestMethod "$api/incidents/<incident-id>/remediations" -Headers $headers | ForEach-Object { $_ } |
    Format-Table id, actionType, riskLevel, status
Invoke-RestMethod -Method Post "$api/remediations/<proposal-id>/approve" -Headers $headers `
    -ContentType 'application/json' -Body '{"reason": "Errors started with the deploy"}'   # reason required for HIGH risk
Invoke-RestMethod "$api/remediations/<proposal-id>/execution" -Headers $headers   # a single object: no ForEach-Object
Invoke-RestMethod "$api/incidents/<incident-id>/audit-log" -Headers $headers | ForEach-Object { $_ } |
    Format-Table action, actor, createdAt
```

Proposals approved **before** this feature have no event. Queue them through the outbox (never straight to
Redis); the command is dry-run by default:

```sh
cd apps/ai-agent-worker
python -m agent_worker.enqueue_approved            # lists APPROVED proposals without execution and without event
python -m agent_worker.enqueue_approved --apply    # one outbox event + one audit row (actor enqueue-approved) each;
                                                   # stable UUID5 eventId, row lock per proposal: safe to re-run
```

### Health semantics

| Probe | Checks | Redis down | PostgreSQL down |
|-------|--------|------------|-----------------|
| core-api `/actuator/health` (diagnostic; components only for ADMIN tokens) | all components | 503, `redis: DOWN` | 503 |
| core-api `/actuator/health/liveness` | process state | 200 | 200 |
| core-api `/actuator/health/readiness` (Compose healthcheck) | app state + PostgreSQL | **200**: incidents are accepted, events wait in the outbox | 503 (within ~3 s) |
| worker `python -m agent_worker.health` (Compose healthcheck) | Redis + both consumer groups (`incident-investigators`, `remediation-executors`), PostgreSQL + `investigations`, `remediation_proposals`, `audit_logs`, `remediation_executions`, `alert_receipts`, `remediation_verifications` (V3, V5, V6, V9, V10) and the column `investigations.evidence` (V11) | unhealthy | unhealthy |

core-api does not need Redis to serve requests: the outbox keeps every event and retries until Redis is
back. The worker cannot do anything without either dependency, so both are mandatory for it.

## Endpoints

Every endpoint except the health ones needs `Authorization: Bearer <token>`: 401 without a valid token,
403 when the token's role is not listed (see [API tokens](#api-tokens-authentication)).

| Method | Path                       | Roles | Notes                                                 |
|--------|----------------------------|-------|-------------------------------------------------------|
| GET    | `/actuator/health`         | public | Overall status (`UP`/`DOWN`, 503 if any component is down). Components (db, redis, diskSpace, …) and details only with an ADMIN token |
| GET    | `/actuator/health/liveness` | public | Process alive; no external dependency |
| GET    | `/actuator/health/readiness` | public | Ready to serve: PostgreSQL + app state. **Redis is not required** (Compose healthcheck) |
| GET    | `/api/v1/me`               | every role (INGEST too) | `{"username", "role"}` of the token's user |
| POST   | `/api/v1/incidents`        | INGEST, ADMIN | 201 + `Location`; 400 problem+json on invalid input   |
| POST   | `/api/v1/alerts/alertmanager` | INGEST, ADMIN | Alertmanager webhook (payload version 4). Per alert: `firing` with a new episode (fingerprint + `startsAt`) → incident (same path as `POST /incidents`; `serviceName` = label `service`, severity from label `severity`: critical→CRITICAL, high→HIGH, warning→MEDIUM, info→LOW, else MEDIUM; title = annotation `summary`, else `alertname`); a known episode → only `last_seen_at`; `resolved` → episode RESOLVED + audit row `ALERT_RESOLVED`. 200 `{"created", "deduplicated", "resolved", "ignored", "skipped", "incidentIds", "skippedAlerts": [{"index", "reason"}]}`. An alert without label `service` or otherwise malformed is skipped, the rest of the batch still runs. 400 `Invalid alert payload` (not JSON, `version` ≠ "4", `alerts` not an array, more than 100 alerts); 413 for a body over 256 KB |
| GET    | `/api/v1/incidents?limit=&cursor=&severity=&serviceName=&investigationStatus=` | VIEWER, APPROVER, ADMIN | Newest first: `{"items": [...], "nextCursor"}`. Keyset pagination on `(createdAt, id)`: pass `nextCursor` back as `cursor` (opaque; null on the last page). `limit` 1..100 (default 20); filters `severity`, `serviceName` (exact) and `investigationStatus` (`COMPLETED`, `FAILED`, `PENDING` = no investigation yet). Each item: `id`, `source`, `serviceName`, `severity`, `title`, `createdAt`, `investigation` (`status`, `priority`, `category`, `processorVersion`, or null) and `pendingProposals` (PROPOSED and not expired). 400 `Invalid query` for a bad parameter or cursor |
| GET    | `/api/v1/incidents/{id}`   | VIEWER, APPROVER, ADMIN | 200, or 404 problem+json when missing. `alert` is null, or for an incident from Alertmanager `{"status": "FIRING"\|"RESOLVED", "alertname", "fingerprint", "startsAt", "lastSeenAt", "resolvedAt"}` |
| GET    | `/api/v1/incidents/{id}/investigation` | VIEWER, APPROVER, ADMIN | 200, with `evidence` (the metric snapshot the AI received: `source`, `window`, `metrics`, `topErrorTypes`; null when there was none); 404 `Investigation not found` (not stored yet); 404 `Incident not found`; 400 malformed UUID |
| GET    | `/api/v1/ai-usage/summary?from=&to=` | VIEWER, APPROVER, ADMIN | AI gateway usage in `[from, to)` (ISO-8601 with offset; default last 24 h; at most 31 days); 400 `Invalid time range` |
| GET    | `/api/v1/incidents/{id}/remediations` | VIEWER, APPROVER, ADMIN | Remediation proposals of the incident (status `EXPIRED` once past `expiresAt`); 404 `Incident not found` |
| POST   | `/api/v1/remediations/{id}/approve` | APPROVER, ADMIN | Optional body `{"reason"}`; actor = the token's user. 200; 400 missing `reason` for HIGH risk, or `actor` in the body; 404; 409 already decided / expired / no longer valid for the catalog. Records the decision and queues `remediation.approved` (outbox) |
| POST   | `/api/v1/remediations/{id}/reject` | APPROVER, ADMIN | Body `{"reason"}` (required); actor = the token's user. 200; 400; 404; 409 already decided / expired |
| GET    | `/api/v1/remediations/{id}/execution` | VIEWER, APPROVER, ADMIN | Read-only execution of the proposal (`RUNNING`/`SUCCEEDED`/`FAILED`, `executor`, `result`, `error`, times) and `verification` (null, or `{"status": "PENDING"\|"RECOVERED"\|"NOT_RECOVERED"\|"NOT_APPLICABLE", "checkedAt", "details"}`); 404 `Remediation execution not found` (none yet); 404 `Remediation proposal not found` |
| GET    | `/api/v1/incidents/{id}/audit-log` | VIEWER, APPROVER, ADMIN | Append-only history (`PROPOSED`, `APPROVED`, `REJECTED`, `EXPIRED`, `EXECUTION_STARTED`, `EXECUTION_SUCCEEDED`, `EXECUTION_FAILED`, `EXECUTION_REFUSED`, `EXECUTION_ENQUEUED`, `REMEDIATION_VERIFIED`, `REMEDIATION_NOT_RECOVERED`, `ALERT_RESOLVED`) in insertion order; 404 `Incident not found` |

```sh
curl -X POST localhost:8080/api/v1/incidents -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{
  "source": "prometheus",
  "serviceName": "checkout",
  "severity": "HIGH",
  "title": "5xx spike",
  "rawPayload": {"alertname": "HighErrorRate"}
}'
```

`severity`: `CRITICAL | HIGH | MEDIUM | LOW`. New incidents start with `status` `OPEN`.
`rawPayload` must be a JSON object and is stored as `jsonb`.

## Event flow (transactional outbox)

1. `POST /api/v1/incidents` saves the incident **and** an `outbox_events` row in the same database
   transaction. If either insert fails, both are rolled back.
2. `OutboxPublisher` runs every `OUTBOX_POLL_INTERVAL`. It locks the oldest unpublished rows
   (`FOR UPDATE SKIP LOCKED`, so several instances can run safely) and appends each one to the
   Redis Stream named after the event type (`XADD incident.created`).
3. A row gets `published_at` and `stream_message_id` **only after Redis returns the entry id**.
4. If Redis is unavailable, the row stays unpublished, `attempts` and `last_error` are updated, and the
   batch stops so order is preserved. The next run retries it. The API keeps accepting incidents
   while Redis is down.

Delivery is **at-least-once**: a crash after XADD but before the database commit re-publishes the
event, so consumers must de-duplicate by `eventId`.

Stream entry fields:

| Field | Value |
|-------|-------|
| `eventId` | UUID, same as the outbox row id |
| `eventType` | e.g. `incident.created` |
| `event` | JSON envelope (below) |

```json
{
  "eventId": "66899551-7456-4f1d-b57a-c7a20ee64153",
  "eventType": "incident.created",
  "occurredAt": "2026-12-07T09:07:11.419269Z",
  "aggregateType": "incident",
  "aggregateId": "ba507fb6-d9d7-4322-bcab-ecf46f898333",
  "payload": {
    "incidentId": "ba507fb6-d9d7-4322-bcab-ecf46f898333",
    "source": "prometheus",
    "serviceName": "checkout",
    "severity": "HIGH",
    "title": "5xx spike",
    "status": "OPEN",
    "createdAt": "2026-12-07T09:07:11.419269Z",
    "rawPayload": {"alertname": "HighErrorRate"}
  }
}
```

Inspect the stream locally:

```sh
docker compose -f infra/docker-compose.yml exec redis redis-cli XRANGE incident.created - +
```

## Python worker (consumer)

`apps/ai-agent-worker` runs two consumers and the recovery verifier in one process (one thread each). The second
consumer,
`remediation.approved` / **`remediation-executors`**, is described in
[Remediation execution](#remediation-execution). The first consumes `incident.created` with
consumer group **`incident-investigators`**:

- validates the envelope and payload; invalid or unsupported events go to the
  `incident.created.dead-letter` stream and are acknowledged, so the worker never crashes on them;
- **stores each result in PostgreSQL** (`investigations`, Flyway V3) and runs `XACK` only **after**
  the insert is committed;
- **idempotency rule**: one investigation per `eventId`, enforced by `UNIQUE(event_id)` and
  `INSERT ... ON CONFLICT DO NOTHING`. Later copies of that `eventId` are only acknowledged;
- **ack only after success**: if processing fails or PostgreSQL is unavailable, the entry stays
  pending and is retried via `XAUTOCLAIM`. An event whose incident does not exist goes to dead-letter;
- **retry limit / poison events**: processor or data errors are retried up to `MAX_DELIVERY_ATTEMPTS`
  (default 5; crashes mid-processing count too). Then the worker records a `FAILED` investigation
  (never replacing an existing `COMPLETED` one), dead-letters the entry with metadata (`originalStream`,
  `originalMessageId`, `eventId`, `eventType`, `deliveryCount`, `failureReason`, `failedAt`, …) and
  acknowledges it, so it cannot block other events. **Redis/PostgreSQL outages never count** toward
  the limit: they are retried with backoff (see [`architecture.md`](architecture.md#retry-limit-and-poison-events));
- reconnects to Redis and PostgreSQL with capped exponential backoff and shuts down gracefully on
  SIGINT/SIGTERM;
- **processor** (`PROCESSOR_MODE`): `placeholder` (default) uses deterministic rules
  (`processor_version = deterministic-placeholder-v1`, `root_cause`/`confidence` NULL); `gemini` asks
  Gemini through LiteLLM (`processor_version = litellm:gemini/<model>`, with `root_cause` and
  `confidence`). An **invalid AI answer** (not JSON, schema violation, truncated) is never stored as
  `COMPLETED`: it counts as a failed attempt and is retried up to `MAX_DELIVERY_ATTEMPTS`. A **timeout,
  rate limit (429) or gateway error** leaves the entry pending without using up an attempt (or, with
  `AI_FALLBACK=placeholder`, the deterministic processor answers) and starts an **AI cooldown**: no
  request is sent for any event until it ends (about 30 s, doubling per consecutive failure up to
  30 min, at least the gateway's `Retry-After` / `retryDelay`). Pending events are never failed or
  dead-lettered by an outage; the first successful answer resets the cooldown.

Investigation storage:

| Column | Notes |
|--------|-------|
| `id`, `incident_id` (FK, UNIQUE), `event_id` (UNIQUE) | One investigation per incident and per event |
| `status` | `COMPLETED`, or `FAILED` when the worker gave up after `MAX_DELIVERY_ATTEMPTS` (reason in `summary`) |
| `summary`, `root_cause`, `confidence` (0–1) | `root_cause`/`confidence` set by Gemini; NULL for the placeholder (not assessed) |
| `recommended_actions` | JSON array of strings |
| `priority`, `category`, `processor_version` | e.g. `P1`, `latency`, `deterministic-placeholder-v1` or `litellm:gemini/<model>` |
| `created_at`, `updated_at` | Timestamps |

The worker is the only writer; core-api only reads the table. **Flyway (core-api) creates the table**. In Compose the
worker starts only after core-api is healthy (migrations done); its own readiness gate
(`python -m agent_worker.health`, also its Compose healthcheck) still checks that the table exists.

```sh
curl -H "Authorization: Bearer $TOKEN" localhost:8080/api/v1/incidents/<incident-id>/investigation
```

Run it in Docker together with the stack:

```sh
docker compose -f infra/docker-compose.yml --profile worker up -d --build --wait
docker compose -f infra/docker-compose.yml logs -f core-api ai-agent-worker
```

or locally (see [`apps/ai-agent-worker/README.md`](../apps/ai-agent-worker/README.md) for all settings).

Backfill for incidents that have no investigation (e.g. created before Flyway V3); dry-run by default:

```sh
cd apps/ai-agent-worker
python -m agent_worker.backfill            # lists incidents without investigation, writes nothing
python -m agent_worker.backfill --apply    # creates them: placeholder processor, synthetic UUID5 event_id,
                                           # one transaction per incident, never overwrites, safe to re-run
```

## Test

Docker must be running: the integration tests start PostgreSQL 17 and Redis 8 with Testcontainers.

```sh
# Java (JDK 25, Maven 3.9+)
cd apps/core-api
mvn -B test

# Python (3.12+; CI uses 3.14)
cd apps/ai-agent-worker
python -m venv .venv && .venv/Scripts/activate     # Linux/macOS: source .venv/bin/activate
python -m pip install -e ".[dev]"
python -m pytest

# checkout-demo (Python 3.12+)
cd apps/checkout-demo
python -m venv .venv && .venv/Scripts/activate     # Linux/macOS: source .venv/bin/activate
python -m pip install -e ".[dev]"
python -m pytest

# Dashboard (Node.js 22.13+ / 24+)
cd apps/dashboard
npm ci && npm run lint && npm run typecheck && npm test && npm run build

# Prometheus rules and Alertmanager config, with the tools of the pinned images (Git Bash: prefix MSYS_NO_PATHCONV=1)
docker run --rm -v "$PWD/infra/prometheus:/etc/prometheus:ro" --entrypoint /bin/promtool prom/prometheus:v3.17.0 check config /etc/prometheus/prometheus.yml
docker run --rm -v "$PWD/infra/prometheus:/etc/prometheus:ro" -w /etc/prometheus/tests --entrypoint /bin/promtool prom/prometheus:v3.17.0 test rules checkout-demo-test.yml
printf dummy > /tmp/dummy-token   # a dummy, never a real token
docker run --rm -v "$PWD/infra/alertmanager/alertmanager.yml:/etc/alertmanager/alertmanager.yml:ro" -v /tmp/dummy-token:/etc/alertmanager/secrets/ingest-token:ro --entrypoint /bin/amtool prom/alertmanager:v0.35.1 check-config /etc/alertmanager/alertmanager.yml

# Compose files
docker compose -f infra/docker-compose.yml config -q
docker compose -f infra/docker-compose.yml --profile worker config -q
docker compose -f infra/docker-compose.yml --profile worker --profile ai --profile ui --profile demo config -q
docker compose -f infra/docker-compose.yml --profile ui build dashboard
```

What the suites cover:

- **Java (258 tests)**: unit and `@WebMvcTest` tests (with the real `SecurityConfig` and a fake token
  authenticator), plus Testcontainers integration tests:
  `IncidentApiIntegrationTest`, `OutboxIntegrationTest`, `OutboxFailureIntegrationTest`,
  `InvestigationIntegrationTest` (11 tests: V3 and V11 schema, read endpoint with and without `evidence`), `AiUsageIntegrationTest` (V4 schema and
  the usage summary), `RemediationIntegrationTest` (12 tests: V5 schema, approve/reject with audit rows,
  reason rules, expiry, a real concurrent double approval with one 200 and one 409, append-only
  audit_logs, exactly one outbox event per approval), `RemediationExecutionIntegrationTest` (8 tests:
  approve writes one `remediation.approved` outbox event, reject/expiry write none, publishing to its own
  stream leaves `incident.created` alone, V6 and V10 schema, the execution endpoint with and without `verification`), `HealthIntegrationTest`, and
  `HealthWithoutRedisIntegrationTest` (only PostgreSQL runs; readiness stays UP),
  `AlertmanagerWebhookIntegrationTest` (12 tests: a body captured from Alertmanager v0.35.1, an incident through the normal incident path with one
  `incident.created` outbox event, a repeated notification deduplicated, a new `startsAt` as a new episode,
  resolution with one `ALERT_RESOLVED` audit row and repeats ignored, resolved without a receipt ignored, a mixed
  batch with skipped alerts, 400 and 413 limits, concurrent webhooks for one alert creating one incident, and a
  deterministic lost claim that rolls back its incident), `IncidentListIntegrationTest` (17 tests: keyset pages with tied timestamps and inserts between pages
  have no duplicates or gaps, filters, the investigation headline, `pendingProposals` without expired or
  decided proposals, 400 for every invalid parameter or a tampered cursor),
  `SecurityIntegrationTest` (67 tests: the full role × endpoint matrix incl. the Alertmanager webhook, `GET /api/v1/me` for every role with 200/201/403, the same 401 for
  missing, unknown, revoked and expired tokens and inactive users, public probes, health components for
  ADMIN only, the token user as decision actor, `actor` in the body refused, `last_used_at` at most once
  per minute), `TokenCliIntegrationTest` (5 tests: the token is printed once and only its hash is stored,
  revoke gives 401, list shows no token or hash, refusals, Flyway on a fresh database and no web server),
  and `ApiTokenLogSafetyIntegrationTest` (no token in the logs at TRACE, for accepted and refused requests
  and the CLI). They use the `test` profile, which turns off the scheduled outbox publisher; tests call
  `OutboxPublisher` directly. The auto-configured MockMvc sends an ADMIN token by default (`TestApiTokens`).
- **Python (814 tests)**: `fakeredis` and an in-memory repository for the consumer and health logic;
  `tests/test_sanitizer.py` and `tests/test_ai_processor.py` cover the sanitizer and the Gemini processor
  with LiteLLM mocked (`httpx.MockTransport`; no API key or network needed); `tests/test_ai_eval.py`
  (37 tests) runs the evaluation fixtures in `tests/fixtures/ai_eval/` (normal incident, prompt
  injection, fake credentials, PII, long log, oversized payload, an alert with a metric snapshot dominated by
  `db_timeout`, invalid/empty/leaking model answers);
  `tests/test_metrics_enricher.py` (119 tests) covers the metric snapshot against a fake Prometheus on 127.0.0.1 (the
  exact queries, the summary, injection attempts through the service name, timeout, non-200, redirect, oversized and
  broken answers, no data) and that a failure never fails the investigation or counts as an attempt;
  `tests/test_ai_usage.py` (48 tests) covers usage parsing, latency, cost estimates and best-effort
  recording; `tests/test_ai_usage_persistence.py` (11 tests) writes `ai_usage` rows to a Testcontainers
  PostgreSQL with V1..V4 applied (and checks the worker without V4);
  `tests/test_remediation.py` (62 tests) covers the catalog, parameter validation, `proposedActions`
  handling and its logs, and compares the catalog with `RemediationAction.java` and the V5 constraints;
  `tests/test_remediation_persistence.py` (10 tests) stores proposals and audit rows in a Testcontainers
  PostgreSQL with V1..V5 (atomic with the investigation, no duplicates on retry, append-only audit_logs);
  `tests/test_http_restart.py` (88 tests) covers the real restart against a scripted transport and a fake server on
  127.0.0.1 (bootId change, 401/409, timeout, no retry), the hybrid routing, the allowlist and settings, and that
  the token never reaches a result, error, audit row or log;
  `tests/test_remediation_verification_persistence.py` (26 tests) covers the cooldown read from PostgreSQL and the
  recovery verification (RECOVERED, NOT_RECOVERED, NOT_APPLICABLE, two concurrent workers);
  `tests/test_remediation_executor.py` (44 tests) covers the simulated executor, its settings (an unknown
  `REMEDIATION_EXECUTOR` stops startup), the event contract against the Java record, refusal rules, outages
  (event pending, executor not called), the multi-thread run loop, and the static "no subprocess/Docker/
  Kubernetes, httpx only in three modules" check; `tests/test_remediation_execution_persistence.py` (14 tests) executes against a
  Testcontainers PostgreSQL with V1..V6 (SUCCEEDED/FAILED with audit rows, duplicates run once, a stale
  RUNNING row becomes FAILED "interrupted" without re-running, refused proposals are dead-lettered);
  `tests/test_enqueue_approved.py` (5 tests) checks that the dry-run writes nothing, that `--apply` is
  idempotent, and that the queued event is executed end to end;
  `tests/test_deepseek_provider.py` (29 tests) covers DeepSeek as the provider (model
  `deepseek/deepseek-flash`, `processor_version`, sanitizer, schema, retry limit, dead-letter,
  cooldown, fallback, and that the provider key reaches only the gateway);
  `tests/test_ai_cooldown.py` (63 tests) covers the AI cooldown (Retry-After, exponential backoff,
  jitter bounds, no requests during the cooldown, pending entries, recovery, fallback, clean logs) with a
  fake clock; an autouse fixture blocks every real HTTP request (except to a test's own fake server), so no test can reach Gemini;
  `tests/test_persistence.py` (14 tests) and `tests/test_backfill.py` (13 tests) run against a
  Testcontainers PostgreSQL with core-api's Flyway scripts applied.
- **checkout-demo (99 tests)**: the admin endpoints (token right, wrong, empty, file missing; 409 on a short uptime;
  202 followed by the exit; nothing secret in the logs), every chaos switch, the 400 limits (out of range, wrong JSON types, NaN,
  extra fields, an unknown `errorType`, broken JSON; no input echoed), reset, state in memory only, the metric series and histogram
  buckets, the traffic generator and its in-flight bound, with a fake clock (no real waiting).
- **Prometheus rules**: `infra/prometheus/tests/checkout-demo-test.yml` (promtool): 30 % errors fire
  `CheckoutDemoHighErrorRate` after `for: 1m`, 5 % and no traffic never do; p95 latency and `up == 0`.
- **Dashboard (41 tests)**: Vitest + React Testing Library against a fake API (MSW; unknown requests
  fail the test): login success and failure, a 401 clears the token and returns to login, the token never
  reaches the URL, `localStorage`, request URLs, the page or the console, no approve/reject for VIEWER, the
  reason rules (reject, HIGH approve), clear 400/403/409 messages, execution polling, "Load more" with
  `nextCursor`, HTML from the API shown as text, auto-refresh only while visible, the AI cost windows, the alert
  line of an incident from Alertmanager, the recovery badge and its polling, the Evidence section.

Without a reachable Docker daemon the integration tests **skip themselves** (locally convenient, but
the run is then incomplete). CI does not allow that; see below.

## CI

`.github/workflows/ci.yml` runs on pushes to `main`/`master`, on pull requests, and manually
(`workflow_dispatch`), on GitHub-hosted `ubuntu-24.04` runners (Docker included). Six parallel jobs:

| Job | Steps |
|-----|-------|
| `compose` | `docker compose ... config -q` for the default, `worker`, `worker` + `ai`, `+ ui` and all four profiles; checks that the default profile is still only `postgres redis`, that `ui` is `core-api dashboard postgres redis`, that `demo` is `alertmanager checkout-demo core-api postgres prometheus redis`, that every published port of every profile is bound to 127.0.0.1, that Prometheus and Alertmanager use pinned `v…` tags, that the Alertmanager token is a read-only file mount (no token variable), and that the executor is `simulated` by default, the restart token is mounted read-only into the worker and checkout-demo only, and no service gets the Docker socket |
| `java` | Temurin JDK 25 (Maven cache keyed on `pom.xml`) → `docker info` → `mvn -B test` → report check |
| `python` | Python 3.14 (pip cache keyed on `pyproject.toml`) → `docker info` → `pip install -e ".[dev]"` → `python -m pytest --junitxml=...` → report check |
| `checkout-demo` | Python 3.14 (pip cache keyed on `pyproject.toml`) → `pip install -e ".[dev]"` → `python -m pytest --junitxml=...` → report check (`tests.test_app=60`, `tests.test_admin=39`) |
| `monitoring` | Reads the Prometheus and Alertmanager images from the resolved Compose config (so the checks use the same versions) → `promtool check config` → `promtool check rules` → `promtool test rules` → `amtool check-config` with a dummy token file created for that step only |
| `dashboard` | Node.js latest LTS (`lts/*`, npm cache keyed on `package-lock.json`) → `npm ci` → lint → typecheck → test (Vitest, fake API) → build |

**Report check**: `.github/scripts/check_test_reports.py` reads the JUnit XML reports and fails the job
if any test was skipped, or if a Testcontainers class/module ran fewer tests than expected (`--expect
NAME=COUNT`, e.g. `tests.test_persistence=14`). A runner without Docker therefore fails, instead of
passing green with skipped integration tests. When adding integration tests, raise the counts in
`ci.yml`. Test reports are uploaded as artifacts when a job fails.

The workflow uses a read-only token (`permissions: contents: read`, `persist-credentials: false`) and
no secrets and restarts nothing: pytest runs with `PROCESSOR_MODE=placeholder`, `REMEDIATION_EXECUTOR=simulated` and empty `GEMINI_API_KEY` /
`LITELLM_MASTER_KEY`, LiteLLM is mocked, and real network calls fail the test. Test databases are
throwaway containers. The Python report check also expects `tests.test_ai_eval=37`, `tests.test_metrics_enricher=119`, `tests.test_ai_cooldown=63`, `tests.test_deepseek_provider=29`, `tests.test_ai_usage_persistence=11` and
`tests.test_remediation_persistence=10`, `tests.test_remediation_execution_persistence=14`,
`tests.test_remediation_verification_persistence=26`, `tests.test_http_restart=88` and `tests.test_enqueue_approved=5`, and the Java check `AiUsageIntegrationTest=7`,
`RemediationIntegrationTest=12`, `RemediationExecutionIntegrationTest=8`, `SecurityIntegrationTest=67`,
`IncidentListIntegrationTest=17`, `AlertmanagerWebhookIntegrationTest=12`,
`TokenCliIntegrationTest=5` and `ApiTokenLogSafetyIntegrationTest=1`. The
compose job also checks the resolved config: `GEMINI_API_KEY` / `DEEPSEEK_API_KEY` go to the `litellm`
service only, never to the worker.

Run the same checks locally (from the repo root, after the tests above):

```sh
python .github/scripts/check_test_reports.py --expect InvestigationIntegrationTest=11 apps/core-api/target/surefire-reports/TEST-*.xml
(cd apps/ai-agent-worker && python -m pytest --junitxml=test-results/junit.xml)
python .github/scripts/check_test_reports.py --expect tests.test_persistence=14 apps/ai-agent-worker/test-results/junit.xml
```
