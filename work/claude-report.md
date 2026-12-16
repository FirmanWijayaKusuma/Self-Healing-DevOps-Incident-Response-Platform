# Claude Code Report

## Task 010: metric evidence from Prometheus for the AI investigation

Date: 2026-12-15 · Status: **Implemented, validated and smoke-tested end to end on the real local stack with DeepSeek (section 4b). All suites green with 0 skipped tests. The enricher was also run in isolation against a real Prometheus and checkout-demo (section 4).** Claude created no token and did not touch `infra/.env`, `graphify-out/` or `infra/secrets/`.

### 1. Change

**checkout-demo:**
- `POST /chaos/errors` accepts an optional `errorType`: `db_timeout`, `payment_gateway_error`, `inventory_unavailable` or `internal_bug` (default). Anything else is a 400. `GET /chaos` shows it as `error_type`; a reset restores the default.
- `checkout_requests_total{outcome, error_type}`; a success has `error_type="none"`. The five possible series exist from the start.
- The alert rules sum over the new label and are unchanged. The promtool test now uses two error types.

**Worker:**
- `metrics_enricher.py`: four fixed queries for an Alertmanager incident of a service with a template. Result: request rate, error ratio and p95 latency (now, min, max, last over 15 minutes), the top 3 error types and the window.
- `sanitizer.evidence_context()`: the usual redaction and injection filter, 60 characters per string, 1500 in total.
- Prompt `v5` with a separate `<metric_evidence>` block. The answer schema is unchanged.
- Settings `METRICS_ENRICHMENT_ENABLED` and `PROMETHEUS_URL`, checked at startup. Readiness also checks the V11 column.

**core-api:** Flyway V11 `investigations.evidence JSONB NULL` (V1..V10 unchanged); `evidence` in `GET /api/v1/incidents/{id}/investigation` (additive).

**Dashboard:** section "Evidence" on the incident page: metrics table and top error types, as plain text.

**Infra, CI, docs:** Compose and `.env.example` settings, `--expect` counts (new: `test_metrics_enricher`), README, `docs/architecture.md` ("Metric evidence (Prometheus)"), worker and checkout-demo READMEs.

### 2. Files

- New: `metrics_enricher.py`, `test_metrics_enricher.py`, fixture `12_metrics_evidence.json`, `V11__add_investigation_evidence.sql`, `Evidence.tsx`, `evidence.test.tsx`.
- Changed, worker: `ai_processor.py`, `config.py`, `health.py`, `http_restart.py` (docstring), `main.py`, `persistence.py`, `processor.py`, `redis_consumer.py`, `sanitizer.py`, and the tests `conftest.py`, `test_ai_eval.py`, `test_ai_usage_persistence.py`, `test_persistence.py`, `test_remediation.py`, `test_remediation_executor.py`.
- Changed, checkout-demo: `app.py`, `test_app.py`, `README.md`.
- Changed, core-api: `Investigation.java`, `InvestigationResponse.java`, `InvestigationControllerTest.java`, `InvestigationIntegrationTest.java`.
- Changed, dashboard: `types.ts`, `IncidentDetailPage.tsx`.
- Changed, other: `ci.yml`, `docker-compose.yml`, `.env.example`, Prometheus rule file (comment only) and its test, `README.md`, `docs/architecture.md`, worker `README.md`, `work/next-steps.md`, this report.

### 3. Design decisions

1. **The incident never becomes part of a query.** The service name selects a template by exact match. The only inserted value is the template's own job name, checked by regex.
2. **All or nothing.** If one query fails there is no evidence, because half a picture could mislead the model.
3. **The 3 s limit covers everything.** The queries run in a daemon thread, because httpx does not limit name resolution or the sum of several requests.
4. **`now` and `last` are separate.** `now` is null when the series has ended; `last` is the last known value.
5. **`incidentAgeSeconds` was added to the window.** After a long AI outage the metrics may look healthy again, and the model must be able to tell why.
6. **The enricher runs inside the AI processor**, so nothing is queried during the AI cooldown or in placeholder mode, and a fallback result has no evidence.
7. **What is stored is what was sent.** The dashboard shows exactly the model's input.
8. **Compose default `true` for every profile, not only `demo`.** A Compose default cannot depend on a profile (tested). Without `demo` the stack produces no Alertmanager incidents, and an unreachable Prometheus costs at most 3 s and a warning. The code default is `false`.
9. **Investigation lock 5 s longer** when enrichment is on, so the snapshot does not use up the time reserved for the AI request.
10. **A missing V11 column counts as an outage**, not as a failed attempt: the worker waits for the migration.

### 4. Validation

| Check | Result |
|-------|--------|
| `docker compose config -q`, default and all four profiles | OK |
| core-api `mvn -B test` | 258 tests, 0 failures, 0 skipped |
| worker `pytest` | 814 passed, 0 skipped |
| checkout-demo `pytest` | 99 passed |
| dashboard `npm ci`, lint, typecheck, test, build | OK, 41 tests |
| `promtool check rules` / `test rules` | SUCCESS |
| CI report checks with the `--expect` values, run locally | OK |

**Isolated run** (own Docker network, no published ports, removed afterwards): real checkout-demo image, Prometheus v3.17.0 with the repository's configuration, and the worker image with the real enricher and AI processor. The AI gateway was a stub.

| Situation | Result |
|-----------|--------|
| 50 % errors with `db_timeout`, after a short phase with `internal_bug` | Snapshot in 0.08 s: error ratio 0.42 now, 0.48 max; `db_timeout` 0.78/s, `internal_bug` 0.03/s; sent in the prompt. `CheckoutDemoHighErrorRate` fired |
| checkout-demo stopped for 45 s | Snapshot still available. `now` was not null yet: the 1-minute rate needs up to a minute to end |
| Prometheus stopped, and an unroutable address | No snapshot after 3.0 s, one WARNING, the investigation completed |

### 4b. Smoke test on the real local stack

Run by the user with the real Prometheus, Alertmanager, core-api, worker and dashboard, and DeepSeek as the AI. Times are local (WIB).

| Step | Result |
|------|--------|
| `POST /chaos/errors` with rate 0.5 and `errorType` `db_timeout` | Alert fired; the incident was created automatically at 17:13:30 |
| Evidence the AI received | Request rate 4.982 requests/s (min 4.274); error ratio 55.84 % (min 0 %); p95 latency 0.0095 s; top error type `db_timeout`, 1.969 errors/s |
| Root cause | "Most likely a database dependency timeout" |
| Confidence, category | 50 %, `dependency` |
| Recommended actions | Specific to the database, with the restart as a fallback |
| Reasoning | Ruled out latency and a traffic surge, from the normal p95 and the steady request rate. Stated that the evidence does not yet explain **why** the database times out |

The answer follows prompt `v5`: it names the supporting metrics, and the confidence is in the range for one supporting fact (0.3 to 0.7).

**Before and after enrichment** (same alert, `CheckoutDemoHighErrorRate`, 50 % errors, DeepSeek):

| | Task 008, without evidence | Task 010, with evidence |
|---|---|---|
| Input about the failure | Alert labels and title | Also request rate, error ratio, p95 latency, top error types |
| Root cause | Empty | "Most likely a database dependency timeout" |
| Confidence | 15 % | 50 % |
| Category | `error-rate` (the symptom) | `dependency` (the suspected cause) |
| Other causes ruled out | Not recorded | Latency, traffic surge |
| Recommended actions | Not recorded | Database checks first, restart as a fallback |

This is one run each, not a controlled comparison. Task 009 also added the alert's `description` and `runbook` to the AI context in between (prompt `v4`), and the Task 008 run had no `errorType`. The database root cause can only come from the metric evidence, because `db_timeout` appears nowhere else in the input. How much of the higher confidence comes from the evidence alone was not measured.

### 5. Open points

- **Answer quality rests on one real run** (section 4b), with one error type. The other error types and the latency alert were not tried with a real model. The evaluation fixture uses a fixed model answer, so it checks the request and the storage, not the model.
- The evidence names the error type, not the reason behind it. Recent error messages or deploy events would be the next kind of evidence (`docs/architecture.md`, "Next steps").
- Other environments must rebuild the images of core-api, worker, checkout-demo and dashboard (`up -d --build`). core-api applies V11; until then a new worker waits.
- Investigations from before Task 010 have no evidence; there is no backfill.
- **Fixed after the Task 010 commit: two dashboard tests failed at random on a busy machine.** Both are older than this task, and they had different causes. No application code was changed.
  - `incidents.test.tsx`: the first render took 1.3 to 1.4 s, and Testing Library waits 1 s by default. Fixed with `asyncUtilTimeout: 5000` in `src/test/setup.ts`.
  - `auth.test.tsx`: the `signIn` helper typed a 48-character token key by key, which took up to 5.7 s under load and exceeded Vitest's limit of 5 s per test. `asyncUtilTimeout` does not cover that limit. Fixed by pasting the token (`user.paste`) in `src/test/render.tsx`.
  - Stress test, full suite, six processes at once: 4 of 18 runs failed with the first fix only (all in `auth.test.tsx`), and 0 of 24 with both. The sign-in test now takes 0.9 to 1.5 s under that load.
- If `infra/.env` sets neither new variable, the Compose defaults apply and the feature is on.

## Task 009: real restart of checkout-demo without the Docker socket, plus recovery verification

Date: 2026-12-15 · Status: **Implemented, validated and smoke-tested end to end on the real local stack (section 3b). All suites green with 0 skipped tests. The restart chain was also run in an isolated Compose project (section 3).** Claude did not touch `infra/.env`, `graphify-out/` or the content of `infra/secrets/`, and created no real token; the isolated runs used a fixed dummy string in a temporary folder. The user created the restart token file for the smoke test (git-ignored, not committed).

### 1. Change

**checkout-demo** (`admin.py`, `app.py`, `__main__.py`):
- `bootId` (UUID) and `startedAt` per process, in `/healthz` and `/admin/info`.
- `POST /admin/restart`: bearer token from a file (`hmac.compare_digest`), 503 / 401 / 409 / 202, then a graceful exit with code 75.

**Worker:**
- `REMEDIATION_EXECUTOR=simulated|hybrid`; allowlist `REMEDIATION_RESTART_TARGETS`, validated at startup.
- `http_restart.py` (`http-restart-v1`): info → restart → poll until a new `bootId` is healthy. No retry.
- `execution_store.py`: per-service cooldown from `remediation_executions`; the verification row is written in the success transaction.
- `recovery_verifier.py`: third thread, every 15 s; RECOVERED / NOT_RECOVERED with audit rows.
- Sanitizer: `annotations.description` (as `alertDescription`) and `annotations.runbook`, 500 characters each. Prompt version `v4`.

**core-api:** Flyway V10 `remediation_verifications` (V1..V9 unchanged); `verification` in `GET /api/v1/remediations/{id}/execution` (additive).

**Dashboard:** recovery badge under the execution result, polled every 5 s until final. The execution poll now lasts 90 s (was 60 s), because a real restart may take 60 s.

**Infra and CI:** read-only token mounts, new variables in Compose and `.env.example`, `runbook` on the three rules, CI checks (simulated by default, read-only token mounts, no Docker socket) and new `--expect` counts.

### 2. Design decisions

1. **Exit code 75, restart policy unchanged.** `unless-stopped` restarts on every exit code; a non-zero code also works with `on-failure` and is easy to recognise. uvicorn is stopped through `should_exit`, not a signal, because a signal to PID 1 in a container is ignored without a handler.
2. **`/admin/info` needs the token too** ("the admin endpoints answer 503"). `/healthz` shows the `bootId` without one.
3. **JSON names are camelCase** (`bootId`, `startedAt`), as in the specified 202 answer.
4. **Cooldown counts what may have restarted the service:** SUCCEEDED, RUNNING, interrupted, and "restart requested, not confirmed". A 401, 409 or a cooldown refusal does not count, otherwise every refusal would extend the block. An advisory lock per service makes it safe with two workers.
5. **The executor is chosen before the claim**, so the stored row names the executor that really runs.
6. **Longer Redis lock in hybrid mode** (timeout + 30 s). With the normal 60 s lock a slow restart could be closed as "interrupted" by another worker. The worker's `stop_grace_period` is 75 s for the same reason.
7. **The verifier compares `resolved_at` with the deadline**, not with the current time, so worker downtime does not change the answer.
8. **Short mount syntax for the token.** Unlike Alertmanager, worker and checkout-demo must start without the file. The price: Docker creates an empty directory when it is missing. Both services treat that as "no token"; the README has the repair steps.
9. **The runbook of `CheckoutDemoDown` does not recommend a restart:** a service that is down cannot receive the request.

### 3. Validation

| Check | Result |
|-------|--------|
| `docker compose config -q`, default and all four profiles | OK |
| core-api `mvn -B test` | 255 tests, 0 failures, 0 skipped |
| worker `pytest` | 689 passed, 0 skipped |
| checkout-demo `pytest` | 85 passed |
| dashboard `npm ci`, lint, typecheck, test, build | OK, 35 tests |
| `promtool check rules` / `test rules` | SUCCESS |
| New CI step and report checks with the `--expect` values, run locally | OK |

**Isolated Compose run** (project `t009-smoke`, own volumes, no published ports, dummy token, removed afterwards). Incident, approval and alert receipt were seeded with SQL; Prometheus, Alertmanager and the AI were not part of it:
- Chaos 50 % errors → approved `RESTART_SERVICE` → SUCCEEDED by `http-restart-v1` with a new `bootId`, `downtimeMs` about 5000, chaos gone.
- `docker events`: `die exit=75`, then `start`. A second restart right away got 409.
- Receipt set to RESOLVED → RECOVERED, audit `REMEDIATION_VERIFIED`.
- After a worker restart, a second approved restart → FAILED "restart cooldown active"; checkout-demo was restarted once in total.
- The dummy token was in no container log and not in a `pg_dump`.
- With a directory in place of the token file: `/healthz` 200, admin endpoints 503.

### 3b. Smoke test on the real local stack

Run by the user with the real Prometheus, Alertmanager, core-api, worker and dashboard, and DeepSeek as the AI. `REMEDIATION_EXECUTOR=hybrid`, target `checkout-demo`. Times are local (WIB).

| Time | Step | Result |
|------|------|--------|
| 16:14:57 | `POST /chaos/errors {"rate": 0.5}` | Alert fired; the incident was created automatically |
| | AI investigation (DeepSeek) | Proposed `RESTART_SERVICE` (MEDIUM); the rationale quotes the runbook |
| 16:18:01 | Approved by `firman` | Execution picked up 2 s later |
| 16:18:03 – 16:18:09 | Execution by `http-restart-v1` | SUCCEEDED, `downtimeMs` 5512, `bootId` a4698d4c… → 62678934… |
| | State after the restart | Chaos `error_rate` 0.0; container "Up 44 seconds"; the `bootId` in `/healthz` matches the stored result |
| 16:19:29 | Recovery verification | RECOVERED ("the alert resolved after the restart") |

From chaos to verified recovery took 4 min 32 s, including the wait for the human approval.

### 4. Found on the way

- **Dashboard, found in the smoke test:** the banner "Approved. Waiting for the execution…" stayed after the execution had finished. It was stored as fixed text on approval and never removed. It now shows only while the page is waiting and no final result is known, so it also no longer contradicts the "No final result after 90 s" message. Two new tests (SUCCEEDED with a final verification, and FAILED) fail on the old code.
- The sanitizer did not redact an IPv4 address followed by a full stop ("from 203.0.113.42."). Annotations are sentences, so this mattered now; fixed, with a test.

### 5. Open points

- The token documentation is in README.md and `apps/checkout-demo/README.md`. `infra/secrets/README.md` was left alone because of the rule not to touch that folder; a short section there would help.
- Create `infra/secrets/checkout-demo-restart-token` **before the next `up`, also for the `worker` profile alone**, or Docker creates a directory with that name.
- Earlier notes asked for per-risk approval rules before a real executor. They still do not exist. The one real action is MEDIUM, allowlisted and off by default.
- All targets share one token file; more targets should get their own.

## Task 008: real alert source (checkout-demo + Prometheus + Alertmanager → core-api)

Date: 2026-12-14 · Status: **Implemented, validated and smoke-tested on the real local stack with all profiles (section 4b). Docker Desktop was running; all suites are green with 0 skipped tests.** `infra/.env` and `graphify-out/` were not touched. Claude created no token and no token file; for the smoke test the user created the INGEST token file in `infra/secrets/` (git-ignored, not committed). No token or token prefix appears in this report. No real execution: that is Task 009.

### 1. Change

**core-api: Alertmanager webhook** (package `alert`):
- **`POST /api/v1/alerts/alertmanager`** (INGEST or ADMIN; added to the access matrix):
  - Webhook payload version 4.
  - The body is read by the controller up to 256 KB, then 413, also without `Content-Length`.
  - 400 `Invalid alert payload` for: not JSON, not an object, `version` ≠ "4", `alerts` not an array, or more than 100 alerts.
  - Response 200: `{created, deduplicated, resolved, ignored, skipped, incidentIds, skippedAlerts: [{index, reason}]}`.
- **Mapping** (`AlertmanagerAlert`, pure functions):
  - `serviceName` = label `service`; an alert without it is skipped and counted.
  - Severity: critical→CRITICAL, high→HIGH, warning→MEDIUM, info→LOW, otherwise MEDIUM.
  - Title: `summary`, then `alertname`, then "Alertmanager alert"; cut to 500 characters without splitting a surrogate pair.
  - `source` = `alertmanager`.
  - `rawPayload`: only labels, annotations, startsAt, fingerprint and generatorURL; at most 32 entries per map and values up to 1000 characters, with `truncated` when cut.
  - Malformed alerts (bad status, fingerprint, startsAt or labels) are skipped with a fixed reason; the rest of the batch still runs.
- **Same incident path:**
  - The alert is validated with the same Bean Validation rules (`Validator`) as `POST /api/v1/incidents`.
  - Then `IncidentService.create`: incident plus `incident.created` outbox event in one transaction. There is no duplicated logic.
- **Flyway V9 `alert_receipts`** (V1..V8 unchanged):
  - Columns: id, fingerprint, starts_at, incident_id (FK, UNIQUE), alertname, service_name, status `FIRING|RESOLVED` (CHECK), first_seen_at, last_seen_at, resolved_at.
  - `UNIQUE (fingerprint, starts_at)`; CHECK that `resolved_at` is set exactly when RESOLVED.
- **Dedup per episode** (`AlertIngestService`, one transaction per alert):
  - A known episode only touches `last_seen_at`.
  - A new episode creates the incident, flushes, then `INSERT … ON CONFLICT (fingerprint, starts_at) DO NOTHING`.
  - Losing that race rolls back its own incident and outbox event, and the alert counts as deduplicated.
  - The same fingerprint with a new `startsAt` is a new episode, so a new incident.
- **Resolved:**
  - `UPDATE … SET status='RESOLVED', resolved_at=endsAt WHERE … AND status='FIRING' RETURNING` plus one `audit_logs` row (entity_type ALERT, action ALERT_RESOLVED, actor = the token's username) in the same transaction.
  - No receipt, or already resolved → `ignored`.
- **Errors:** a database error is not swallowed. It returns 5xx and Alertmanager retries, which is safe because each episode is idempotent.
- **`GET /api/v1/incidents/{id}`** gets an extra `alert` field (null, or `{status, alertname, fingerprint, startsAt, lastSeenAt, resolvedAt}`) read from `alert_receipts`. Existing fields are unchanged.
- The dashboard shows an "Alert …: FIRING/RESOLVED" line on the detail page (type + 2 tests).

**`apps/checkout-demo`** (FastAPI + prometheus_client):
- **Endpoints:**
  - `/healthz`, `/metrics`, `POST /checkout`.
  - Chaos: `GET /chaos`, `POST /chaos/errors {rate 0..1}`, `/chaos/latency {ms 0..5000}`, `/chaos/unhealthy {enabled}`, `/chaos/reset`.
  - Strict pydantic models with `extra=forbid` and no NaN/Inf. Errors are a 400 (not 422) that never echoes the input.
- **Traffic generator:** 5 checkouts per second (`CHECKOUT_DEMO_TRAFFIC_RPS` 0..50), with no HTTP and at most 100 in flight.
- **Chaos simulation:** latency is `asyncio.sleep` and errors are a random draw. No CPU burn, no leak. The state lives only in memory, so a restart recovers.
- **Metrics:**
  - `checkout_requests_total{outcome}`; both series start at 0.
  - `checkout_request_duration_seconds` histogram.
  - Gauges for the chaos switches.
- **Docker:** `python:3.14-alpine` (102 MB), user uid 10002, healthcheck via urllib, port `127.0.0.1:8090`.

**Prometheus + Alertmanager** (Compose profile `demo`; core-api is now in `worker`, `ui` and `demo`):
- **Images:** `prom/prometheus:v3.17.0` and `prom/alertmanager:v0.35.1`, ports 127.0.0.1:9090/9093, named volumes.
- **Prometheus:** scrapes checkout-demo every 5 s and evaluates rules every 15 s.
- **Rules** (`infra/prometheus/rules/checkout-demo.yml`): HighErrorRate (> 20 % for 1m, critical), HighLatency (p95 > 1 s for 1m, warning), Down (`up == 0` for 30s, critical). All have `service="checkout-demo"` and a summary/description.
- **Alertmanager:**
  - One webhook receiver to core-api: `send_resolved`, `max_alerts: 100`, group_by `[alertname, service]`, 10s / 30s / 1h.
  - Bearer token from `credentials_file` `/etc/alertmanager/secrets/ingest-token`, mounted read-only from `infra/secrets/alertmanager-ingest-token`.
- **Token file:**
  - `infra/secrets/*` is git-ignored except its README, which explains how to create the file without printing the token (PowerShell as given in the task, plus bash), the symptoms and the fixes.
  - Alertmanager's start command refuses to run without a non-empty, readable token file (see decision 6).
- `.env.example` gets `CHECKOUT_DEMO_PORT`, `PROMETHEUS_PORT`, `ALERTMANAGER_PORT` and `CHECKOUT_DEMO_TRAFFIC_RPS`, none of them secrets. The three API keys stay empty.

**CI:**
- **`compose`:** validates all four profiles, then checks:
  - the `demo` service list;
  - loopback-only ports;
  - pinned `v…` tags;
  - the token is a read-only file mount, not an environment variable.
- **New `checkout-demo` job:** pytest plus the report check, `tests.test_app=46`.
- **New `monitoring` job:** reads both images from the resolved Compose config (so the versions always match), then runs `promtool check config`, `check rules` and `test rules`, and `amtool check-config` with a dummy token file created in `$RUNNER_TEMP` for that step only.
- **Java report check:** `SecurityIntegrationTest=67` and a new `AlertmanagerWebhookIntegrationTest=12`.

### 2. Files

- **Modified:** `.gitignore`, `.github/workflows/ci.yml`, `README.md`, `docs/architecture.md`, `work/claude-report.md`, `infra/docker-compose.yml`, `infra/.env.example`, `apps/ai-agent-worker/tests/test_persistence.py` (`LATEST_MIGRATION = 9`), `IncidentController.java`, `IncidentResponse.java`, `SecurityConfig.java`, `IncidentControllerTest.java`, `SecurityIntegrationTest.java`, `apps/dashboard/src/api/types.ts`, `apps/dashboard/src/pages/IncidentDetailPage.tsx`, `apps/dashboard/src/test/incidents.test.tsx`.
- **New (core-api):**
  - Main code: `alert/AlertmanagerAlert.java`, `alert/AlertIngestService.java`, `alert/AlertReceiptRepository.java`, `alert/AlertmanagerController.java`, `incident/IncidentAlert.java`, `incident/IncidentAlertLookup.java`, `db/migration/V9__create_alert_receipts.sql`.
  - Tests: `alert/AlertmanagerAlertTest.java` (15), `alert/AlertmanagerBodyLimitTest.java` (2), `alert/AlertmanagerWebhookIntegrationTest.java` (12), and the fixture `src/test/resources/alertmanager/firing-v4.json` (a body captured from the real Alertmanager).
- **New (`apps/checkout-demo/`):** `pyproject.toml`, `README.md`, `Dockerfile`, `.dockerignore`, `src/checkout_demo/{__init__,__main__,app}.py`, `tests/test_app.py`.
- **New (infra):** `prometheus/prometheus.yml`, `prometheus/rules/checkout-demo.yml`, `prometheus/tests/checkout-demo-test.yml`, `alertmanager/alertmanager.yml`, `secrets/README.md`.

### 3. Validation

| Check | Result |
|-------|--------|
| `docker compose -f infra/docker-compose.yml config -q` | OK (default services still `postgres redis`) |
| `docker compose ... --profile worker --profile ai --profile ui --profile demo config -q` | OK; `--profile demo` = `alertmanager checkout-demo core-api postgres prometheus redis`, ports 8090/9090/9093/3000 on 127.0.0.1 |
| `cd apps/core-api && mvn -B test` | **253 tests, 0 failures, 0 errors, 0 skipped**, BUILD SUCCESS (was 219: +15 mapping, +2 body limit, +12 webhook integration, +5 security matrix) |
| Report check with the CI `--expect` values | OK; `AlertmanagerWebhookIntegrationTest` 12, `SecurityIntegrationTest` 67 |
| `cd apps/ai-agent-worker && .venv/Scripts/python -m pytest` | **560 passed** (V9 applied by the persistence tests) |
| `cd apps/checkout-demo && .venv/Scripts/python -m pytest` | **46 passed**; report check `tests.test_app=46` OK |
| `cd apps/dashboard && npm ci && npm run lint && npm run typecheck && npm test && npm run build` | OK. 0 lint warnings; **27/27 tests**; build OK |
| `promtool check config` / `check rules` (prom/prometheus:v3.17.0) | SUCCESS (3 rules) |
| `promtool test rules infra/prometheus/tests/checkout-demo-test.yml` | SUCCESS: 30 % errors fire after 1m and not at 45s; 5 % and no traffic never fire; p95 = 1.469 s fires; down fires after 30s |
| `amtool check-config` (prom/alertmanager:v0.35.1, dummy token) | SUCCESS |
| `docker compose ... --profile demo build checkout-demo` and container smoke | OK; uid 10002, metrics move, `{"rate":2}` → 400, healthcheck OK |
| CI workflow YAML | parses; jobs: compose, java, python, checkout-demo, monitoring, dashboard. The `compose` demo check runs green locally against the real config |

### 4. End-to-end check of the alert chain (no token created)

The local stack's database was not touched. I ran an isolated Compose project (`-p am-e2e`) with:
- the real built checkout-demo image;
- Prometheus and Alertmanager with the repository's config files and the pinned images;
- a stub `core-api` (Python HTTP server) that logs every webhook and checks the Authorization header;
- a dummy token file in a temp folder.

| Step | Result |
|------|--------|
| `POST /chaos/errors {"rate":0.3}` | Prometheus fired `CheckoutDemoHighErrorRate`; Alertmanager posted to `/api/v1/alerts/alertmanager` about 85 s later |
| Webhook | `version` "4", `status` firing, labels `alertname/service/severity`, summary as written, fingerprint 16 hex, `startsAt` with milliseconds, `endsAt` `0001-01-01T00:00:00Z`; **Bearer token from the file matched** |
| `POST /chaos/reset` | About 50 s later a `resolved` notification with the **same fingerprint and startsAt** and a real `endsAt`, so it matches the receipt exactly |

The captured firing body is the fixture of a new Java test: it creates the incident, then the same body as resolved resolves it. The stack, its volumes and the temp files were removed afterwards.

Also checked: the token-file guard in an isolated project.
- **Without the file:** Docker Desktop created an empty directory despite `create_host_path: false`, and Alertmanager logged the clear refusal message.
- **With a dummy file** (temp folder, via an override): Alertmanager became healthy.

The stray directory created by that test was removed; `infra/secrets/` holds only `README.md`.

### 4b. Smoke test on the real local stack (all profiles)

Run by the user with `--profile worker --profile ai --profile ui --profile demo` (DeepSeek through LiteLLM, the real
core-api, worker, dashboard, checkout-demo, Prometheus and Alertmanager). Times are local (WIB).

| # | Check | Result |
|---|-------|--------|
| 1 | INGEST token file | Created by the user in `infra/secrets/` (47 bytes); git-ignored, not committed |
| 2 | Stack | 9 services healthy |
| 3 | `POST /chaos/errors {"rate": 0.5}` at 17:02:46 | `CheckoutDemoHighErrorRate` firing at 17:03:20 |
| 4 | Webhook → incident | Created automatically at 17:03:30: source `alertmanager`, severity CRITICAL, service `checkout-demo`; **one** incident for the episode, despite repeated notifications |
| 5 | AI investigation (DeepSeek) | COMPLETED: priority P1, category `error-rate`, confidence 15 %, empty root cause, because the alert payload carries little context (see follow-ups) |
| 6 | `POST /chaos/reset` at 17:04:54 | Alert RESOLVED at 17:05:35; the incident stays OPEN (as designed: closing it is a human decision) |

Every check passed. From chaos to incident took 44 s, and from reset to resolution 41 s.

### 5. Design decisions

1. **Episode = (fingerprint, startsAt).** Alertmanager keeps both stable for the life of an alert and its resolution (confirmed with the real payload). A repeat notification (every `group_interval`, and every retry) is deduplicated; a later re-fire has a new `startsAt`, so it gets a new incident, as asked.
2. **Concurrency is decided by the unique constraint.** The insert is `ON CONFLICT DO NOTHING`, with no check-then-insert. The loser rolls back its incident and outbox event. Two tests cover this:
   - four concurrent senders, over five rounds;
   - a deterministic test in which another transaction holds the key and the test waits until the webhook is actually blocked on the lock (`pg_stat_activity`). This proves the rollback branch.
3. **One transaction per alert.** One bad alert never rolls back the others. Malformed input is *skipped* (counted, with a fixed reason). Database errors still fail the request, so Alertmanager retries instead of losing alerts.
4. **A resolved alert does not close the incident.** It marks the episode and writes an audit row; closing the incident stays a human decision. An already resolved episode → `ignored`, so a repeated resolved notification writes no second audit row.
5. **Body limit in the controller, not a filter.** The body is read as a bounded stream after authentication, so an unauthenticated caller gets 401 without the body being read. `Content-Length` is checked first, and chunked bodies are bounded too (unit test).
6. **Token file plus a start check.** The task asked for `credentials_file` (the token never appears in config, environment or `docker compose config`). Docker Desktop turns a missing bind source into a directory even with `create_host_path: false`, and so do Compose `secrets:` (both tested). Hence the shell check in Alertmanager's command. On Linux Docker Engine `create_host_path: false` already makes `up` fail. Both symptoms are in `infra/secrets/README.md`.
7. **CI uses the images from the Compose file** for promtool and amtool, so a version bump cannot leave CI checking a different version.
8. **checkout-demo has no auth on chaos** and is therefore published on 127.0.0.1 only. `CheckoutDemoDown` is triggered by stopping the container. The `unhealthy` switch affects only `/healthz` (health and metrics are separate signals).
9. **Additive `alert` field** on `GET /incidents/{id}`; POST and list responses are unchanged apart from `alert: null` on the single-incident shape.
10. **Max alerts.** Alertmanager is configured with `max_alerts: 100`, matching the API limit of 100 alerts per request.

### 6. Blockers and follow-ups

- **No blockers.**
- **Full loop with the real core-api:** not possible during implementation, because no token file could be created. The user ran it afterwards (section 4b, 6/6 passed).
- **Follow-ups:**
  - **Backlog (also in `work/next-steps.md`, item 7):** Enrich alert incidents: attach a Prometheus metrics snapshot (error rate, p95 latency and request rate over the last 5 minutes) and a summary of the service's most recent errors to `rawPayload`, so the AI has material for a root cause. Today an Alertmanager incident carries only labels and annotations: the Task 008 smoke test got confidence 15 % and an empty `rootCause`.
  - Task 009: real remediation against checkout-demo.
  - Optionally closing incidents after resolution with review.
  - Alertmanager inhibition (Down suppresses ErrorRate).
  - Metrics on webhook counts.

## Task 007: web dashboard and the two read endpoints it needs

Date: 2026-12-14 · Status: **Implemented, validated and smoke-tested in the browser against the real local stack (see section 4). Docker Desktop was running; all suites are green with 0 skipped tests.** `infra/.env` and `graphify-out/` were not touched. No token was created in the local database, and no token or secret value appears in this report (the dashboard tests use obviously fake strings). The tokens for the browser smoke test were created and revoked by the user, outside this task.

### 1. Change

**core-api (read-only, Task 006 access matrix):**

- **`GET /api/v1/incidents`** (`IncidentListQuery`, `IncidentCursor`, `IncidentPage`, `InvalidIncidentQueryException`, `IncidentController`):
  - Keyset pagination on `created_at DESC, id DESC`. The condition is `(created_at, id) < (cursor)`, and the query fetches `limit + 1` rows to decide on `nextCursor`.
  - The cursor is base64url (no padding) of `<instant>|<uuid>`. It is decoded strictly: length cap, exact UUID round-trip, otherwise 400.
  - `limit` 1..100, default 20. Filters: `severity`, `serviceName` (exact, 1..200 chars), `investigationStatus` `COMPLETED|FAILED|PENDING` (PENDING = no investigation row). Enums are case-insensitive.
  - One SQL statement: LEFT JOIN `investigations` for the headline `{status, priority, category, processorVersion}`, plus a correlated count of `PROPOSED` proposals with `expires_at > now()`. No N+1.
  - Invalid parameters → 400 problem detail `Invalid query`.
- **Flyway V8** (`V8__index_incident_list.sql`, V1..V7 unchanged): `incidents (created_at DESC, id DESC)` and `incidents (service_name, created_at DESC, id DESC)`.
- **`GET /api/v1/me`** (`MeController`) → `{username, role}`. In `SecurityConfig` it is an explicit `authenticated()` rule placed before `GET /api/v1/**`, so INGEST may call it too. Every other contract is unchanged.

**`apps/dashboard` (new):**

- **Stack:** React 19 + Vite 8 + TypeScript 6 in strict mode (`noUncheckedIndexedAccess`, `exactOptionalPropertyTypes`). No UI library and no router library: a 60-line history router. Plain CSS.
- **Pages:**
  - Login: a password field, checked via `/me`.
  - Incident list: filters, "Load more" with `nextCursor`, a pending-proposals badge, and a 15 s refresh that runs only while the tab is visible.
  - Incident detail: the incident, the investigation, proposals with risk and status, the execution for APPROVED proposals, the audit timeline and the raw payload.
  - Approve / reject: only for APPROVER/ADMIN, with a confirmation step. The reason is required for reject and for a HIGH approve. 400/403/409 have specific messages. After an approval the page polls the execution every 2 s, for at most 60 s.
  - AI cost: 24 h / 7 d / 31 d.
- **One API client** (`src/api/client.ts`) adds the bearer header, sends no cookies, and maps problem details to `ApiError`. All responses are typed in `src/api/types.ts` and `any` is a lint error.
- **Token:** kept in `sessionStorage` only. Sign out deletes it. Any 401 deletes it and returns to the login page with a notice.
- **Lint guards:** `dangerouslySetInnerHTML`, `.innerHTML`, `localStorage` and `console` are lint errors.
- **Docker:** multi-stage `node:26-alpine` → `nginxinc/nginx-unprivileged:1.30-alpine` (uid 101). nginx:
  - Proxies `/api/` to `core-api:8080` and falls back to `index.html` for client routes.
  - Serves `/healthz`.
  - Sends a strict CSP (`'self'` only, no inline script or style), `nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, COOP and Permissions-Policy.
  - Uses an access-log format with no headers and no query string.
- **Compose:** service `dashboard` in profile `ui`, on `127.0.0.1:${DASHBOARD_PORT:-3000}`. It waits for core-api to be healthy and has a wget healthcheck on `/healthz`. core-api is now in profiles `worker` and `ui`. `DASHBOARD_PORT=3000` was added to `infra/.env.example`; the three API keys there stay empty.
- **CI:**
  - New `dashboard` job: Node `lts/*` with the npm cache, then `npm ci`, lint, typecheck, test and build.
  - The `compose` job validates all profiles and checks that `ui` = `core-api dashboard postgres redis` with the dashboard port on 127.0.0.1.
  - The Java report check now expects `SecurityIntegrationTest=62` and `IncidentListIntegrationTest=17`.

### 2. Files

- **Modified:** `.github/workflows/ci.yml`, `README.md`, `docs/architecture.md`, `work/claude-report.md`, `infra/docker-compose.yml`, `infra/.env.example`, `apps/ai-agent-worker/tests/test_persistence.py` (`LATEST_MIGRATION = 8`), `IncidentController.java`, `SecurityConfig.java`, `IncidentControllerTest.java`, `SecurityIntegrationTest.java`.
- **New (core-api):** `IncidentCursor.java`, `IncidentListQuery.java`, `IncidentPage.java`, `InvalidIncidentQueryException.java`, `security/MeController.java`, `db/migration/V8__index_incident_list.sql`, `IncidentListIntegrationTest.java`.
- **New (`apps/dashboard/`):**
  - Config and build: `package.json`, `package-lock.json`, `tsconfig.json`, `tsconfig.node.json`, `vite.config.ts`, `eslint.config.js`, `index.html`, `.gitignore`, `.dockerignore`, `Dockerfile`, `nginx.conf`.
  - Source: `src/` with `api/`, `auth/`, `components/`, `pages/`, `router.tsx`, `useVisibleInterval.ts`, `App.tsx`, `main.tsx` and `styles.css`.
  - Tests: `src/test/` (MSW fake API, setup, 4 test files).

### 3. Validation

| Check | Result |
|-------|--------|
| `docker compose -f infra/docker-compose.yml config -q` | OK (default services still `postgres redis`) |
| `docker compose ... --profile worker --profile ai --profile ui config -q` | OK; profile `ui` = `core-api dashboard postgres redis`, dashboard port `127.0.0.1:3000` |
| `cd apps/core-api && mvn -B test` | **219 tests, 0 failures, 0 errors, 0 skipped**, BUILD SUCCESS (was 187: +17 list integration, +14 security matrix/`/me`, +1 controller) |
| Report check with the CI `--expect` values | OK; `IncidentListIntegrationTest` 17, `SecurityIntegrationTest` 62 |
| `cd apps/ai-agent-worker && .venv/Scripts/python -m pytest` | **560 passed** (V8 applied by the persistence tests) |
| `cd apps/dashboard && npm ci && npm run lint && npm run typecheck && npm test && npm run build` | OK. 0 lint warnings; **25/25 tests** (4 files); build 244 kB JS (76 kB gzip), `dist/index.html` without inline script |
| `docker compose -f infra/docker-compose.yml --profile ui build dashboard` | OK (`incident-platform-dashboard:latest`) |
| Image smoke test (standalone container, no stack, no token) | uid 101; all security headers on `/` and on assets; deep link → `index.html`; `/healthz` and the healthcheck command OK; a fake `Authorization` header did not appear in the access log; static files not writable by nginx |

### 4. Browser smoke test (real local stack)

Run by the user in a browser against the real local stack: DeepSeek through LiteLLM, core-api, the worker and the dashboard. No token or token prefix is recorded here.

| # | Check | Result |
|---|-------|--------|
| 1 | Sign in with an ADMIN token | OK; `/me` shows the user `firman` with role ADMIN |
| 2 | Incident list | OK; newest first, pending-proposal badges correct, auto-refresh running |
| 3 | Incident detail | OK; investigation (summary, root cause, confidence, recommended actions) and proposals shown; AI text rendered as plain text |
| 4 | Reject `ROLLBACK_DEPLOYMENT` (HIGH) | OK; without a reason the UI refuses. With a reason → REJECTED, decided by `firman`, no execution result |
| 5 | Approve LOW / MEDIUM proposals | OK; the execution result SUCCEEDED appears without reloading |
| 6 | Revoke the ADMIN token while signed in | OK; the dashboard returns to the login page |
| 7 | AI cost page | OK; the summary is shown |

All 7 checks passed. This closes the "end-to-end run not done" item below.

### 5. Design decisions

- **Keyset, not offset.** Inserts between two requests do not shift pages, so following `nextCursor` gives no duplicates or gaps (tested with tied timestamps and an insert mid-way). `id` breaks ties.
  - The test compares ids as strings, because PostgreSQL orders `uuid` bytewise, unlike Java's `UUID.compareTo`.
- **The cursor is opaque but not signed.** It only marks a position. A forged cursor cannot reach rows the caller could not list anyway, so an HMAC would add a key to manage for no gain.
- **`pendingProposals` uses `expires_at > now()`.** Expiry is applied lazily, on a decision attempt, so expired proposals can still have status PROPOSED in the table.
- **Two indexes only.** Severity and investigation filters scan the `(created_at, id)` index. At this scale a separate index per filter would cost more on writes than it saves.
- **`/me` is its own rule before `GET /api/v1/**`.** INGEST can call it without being able to read anything else. The security matrix test covers it for all four roles.
- **Token in `sessionStorage`.** It is per-tab and gone when the tab closes. An HttpOnly cookie would need a server session and CSRF protection, which the stateless API deliberately does not have. Protection against XSS comes from React text rendering, the lint bans and a CSP that allows no inline or foreign script.
- **Same-origin proxy.** nginx proxies `/api/` to core-api, so core-api needs no CORS configuration and the CSP can use `connect-src 'self'`.
- **The login check passes the token explicitly.** A wrong token at login gives "This token is not valid" and does not trigger the global "session ended" handler.
- **The approve-reason rule is duplicated in the UI on purpose.** It gives clearer feedback. The server stays authoritative, and the 400 message is still shown if the rules ever drift.
- **npm scripts call `node node_modules/<tool>/...` directly.** The repository path contains `&`, which breaks npm's `.bin` cmd shims on Windows. CI (Linux) works either way.
- **Version pins:**
  - TypeScript `~6.0`: typescript-eslint does not support 7 yet.
  - jsdom 29: jsdom 30+ needs Node ≥ 22.22, and the local Node is 22.20.
  - Node `lts/*` in CI and `node:26-alpine` in Docker; `engines` allows 22.13+ and 24+.

### 6. Blockers and follow-ups

- **No blockers.**
- **End-to-end run against the real core-api:** not possible during implementation, because no token could be created. It was done afterwards by the user (section 4, 7/7). A VIEWER sign-in was not part of it; the missing buttons for VIEWER are covered by the dashboard tests and the 403 by the Java security matrix.
- **Token hygiene** (added to the README): never print a token. Copy it with `Set-Clipboard`, then overwrite the clipboard with `" "`. If a token was exposed, revoke it and create a new one.
- **Follow-ups:**
  - a Playwright e2e job against the Compose stack;
  - server-sent events instead of 15 s polling;
  - OIDC (authorization code + PKCE) once an IdP exists.

## Task 006: per-user API token authentication in core-api (Spring Security)

Date: 2026-12-14 · Status: **Implemented, validated and smoke-tested on the local stack (11/11 checks). Docker Desktop was running and all suites are green with 0 skipped tests.** `infra/.env` and `graphify-out/` were not touched. The local stack's database was not written: the CLI smoke test used a throwaway PostgreSQL container. No token or secret value appears in this report.

### 1. Change

- **Flyway V7** (`V7__create_api_users_and_tokens.sql`; V1..V6 unchanged):
  - `api_users`: username unique and `^[a-z0-9._-]{3,64}$`; role CHECK `VIEWER/INGEST/APPROVER/ADMIN`; `active`; timestamps.
  - `api_tokens`: `user_id` FK; `name`; `token_hash` (unique, CHECK 64 lowercase hex); `token_prefix` (CHECK `ipt_` + 4); `created_at`, `expires_at`, `revoked_at`, `last_used_at`. CHECKs: expiry after creation, revocation not before creation.
- **Tokens** (`ApiTokens`): `ipt_` + 32 `SecureRandom` bytes, base64url without padding (47 chars). Stored as SHA-256 hex plus the 8-character prefix only.
- **Stateless Spring Security** (`SecurityConfig`, `ApiTokenAuthenticationFilter`, `DatabaseApiTokenAuthenticator`, `SecurityProblems`):
  - Bearer header only. CSRF, form login, HTTP basic, logout, request cache and sessions are all off.
  - One query checks hash, not revoked, not expired (database clock) and user active.
  - Missing or invalid token → anonymous → 401 where a token is required. Every invalid case gets the same body.
  - Wrong role → 403. Both are `application/problem+json` (`type/title/status/detail/instance`), plus `WWW-Authenticate: Bearer` on 401.
  - Database unreachable during the check → 503.
  - `last_used_at` is touched only when NULL or at least a minute old, with the same condition inside the UPDATE.
  - The default in-memory user auto-configuration is excluded.
- **Access matrix:**
  - Probes are public.
  - `/actuator/health` is public with the summary only; components and details need ADMIN (`when-authorized`, `roles: ADMIN`).
  - `POST /api/v1/incidents`: INGEST, ADMIN.
  - `GET /api/v1/**`: VIEWER, APPROVER, ADMIN.
  - approve / reject: APPROVER, ADMIN.
  - Everything else: `denyAll`.
  - The hierarchy ADMIN > APPROVER > VIEWER is applied by granting every reachable role (`ApiRole.authorities()`).
- **Approve / reject:**
  - The actor is `@AuthenticationPrincipal ApiPrincipal.username()`, written to `decided_by` and `audit_logs.actor`.
  - `DecisionRequest` is now `reason` plus a `@JsonAnySetter` map. `actor` (even `null`) → 400 "actor is derived from the API token; remove it from the request body".
  - The body is optional. Reason rules, 409s, expiry and the outbox event are unchanged.
- **CLI in the jar** (`TokenCli`, `ApiTokenService`):
  - `main` dispatches `create-token` / `revoke-token` / `list-tokens` to a Spring context with `WebApplicationType.NONE`, so Flyway runs first and no web server starts. The outbox poller is off, logging is WARN, and `SecurityConfig` is `@ConditionalOnWebApplication`.
  - `create-token` creates the user when missing (role from `--role`), refuses a role mismatch or an inactive user, and prints the token once as the first stdout line.
  - `revoke-token` refuses unknown or ambiguous prefixes. `list-tokens` shows prefix, user, role, name and times, never the token or hash.
  - Create and revoke write `audit_logs` (entity `API_TOKEN`, entity id = token id, actor `cli`, details without the token).
  - Exit codes: 0 / 1 refused / 2 usage.
- **Unchanged:** the Python worker (except one test constant), LiteLLM, outbox, executor, `enqueue_approved`, backfill and the Docker healthcheck (`/actuator/health/readiness`).

### 2. Files

- Created (main):
  - `security/ApiRole.java`, `ApiPrincipal.java`, `ApiTokens.java`
  - `security/ApiTokenAuthenticator.java`, `DatabaseApiTokenAuthenticator.java`, `ApiTokenAuthenticationFilter.java`
  - `security/SecurityProblems.java`, `SecurityConfig.java`
  - `security/ApiTokenService.java`, `TokenCommandException.java`, `TokenCli.java`
  - `remediation/ActorInRequestBodyException.java`
  - `db/migration/V7__create_api_users_and_tokens.sql`
- Created (test):
  - `security/SecurityIntegrationTest.java`, `TokenCliIntegrationTest.java`, `ApiTokenLogSafetyIntegrationTest.java`
  - `security/ApiTokenAuthenticationFilterTest.java`, `ApiTokensTest.java`, `TokenCliTest.java`
  - Support: `security/TestApiTokens.java`, `WebMvcTestSecurity.java`, `SecurityTestSupport.java`, and `clitest/CliTestApplication.java`.
- Modified:
  - `pom.xml` (`spring-boot-starter-security`), `application.yml`, `CoreApiApplication.java`
  - `remediation/DecisionRequest.java`, `RemediationController.java`, `RemediationService.java`
  - Tests: `TestcontainersConfiguration.java` (imports `TestApiTokens`); the four `@WebMvcTest` classes (import `WebMvcTestSecurity`); `RemediationControllerTest`, `RemediationIntegrationTest`, `RemediationExecutionIntegrationTest` (actor from per-user APPROVER tokens, no `actor` in bodies); `HealthWithoutRedisIntegrationTest`
  - `.github/workflows/ci.yml` (`--expect` for the three new Testcontainers classes)
  - `apps/ai-agent-worker/tests/test_persistence.py` (`LATEST_MIGRATION = 7`, so the worker suites run against a schema with V7)
  - `infra/docker-compose.yml` (comment only: V1..V7)
  - `README.md`, `docs/architecture.md`, this report.

### 3. Validation

| Check | Result |
|-------|--------|
| `docker compose -f infra/docker-compose.yml config -q` | OK |
| `docker compose -f infra/docker-compose.yml --profile worker --profile ai config -q` | OK |
| `cd apps/core-api && mvn -B test` | **187 tests, 0 failures, 0 errors, 0 skipped** (was 107). `SecurityIntegrationTest` 48, `TokenCliIntegrationTest` 5, `ApiTokenLogSafetyIntegrationTest` 1 |
| `cd apps/ai-agent-worker && .venv/Scripts/python -m pytest` | **560 passed, 0 skipped** (`test_persistence` now applies V1..V7) |
| Token pattern `ipt_` + 43 chars in the full Maven output and `target/surefire-reports` | 0 matches |
| Jar smoke test (`mvn -DskipTests package`, `java -jar target/core-api-0.1.0-SNAPSHOT.jar ...` against a throwaway `postgres:17-alpine`) | usage error → exit 2; `create-token` → exit 0, 47-char token on line 1 only, nothing on stderr; `list-tokens` without the token; `revoke-token` → 0, again → 1 "no active token"; Flyway at V7; audit rows `API_TOKEN TOKEN_CREATED cli`, `API_TOKEN TOKEN_REVOKED cli`. Container stopped (`--rm`) |

Tests required by the task, where they are:

- **401:**
  - no token, wrong token, revoked, expired, inactive user, `Basic`, malformed: `SecurityIntegrationTest.missingTokenIs401`, `everyInvalidTokenGetsTheSame401` (byte-identical bodies).
  - revoked by the CLI: `TokenCliIntegrationTest.revokedTokenIs401`.
- **403 / 200 / 201:** `accessMatrix` (9 endpoints × 4 roles, expectations written out explicitly) and `anythingOutsideTheMatrixIsDenied`.
- **Approve actor:** `decisionsAreRecordedAsTheTokenOwner` (`decided_by` and audit actor), plus the remediation integration tests using alice/bob APPROVER tokens.
- **`actor` in body → 400:** `RemediationControllerTest.actorInTheBodyIs400` (approve and reject, incl. `null`), and `SecurityIntegrationTest.actorInTheBodyIsRefusedAndChangesNothing`.
- **Health:** `probesArePublic`, `healthShowsComponentsOnlyToAdmin`.
- **CLI:**
  - `createPrintsTheTokenOnceAndStoresOnlyItsHash` (also checks that no row of `api_tokens` / `api_users` / `audit_logs` contains the token).
  - `listShowsPrefixesButNeverTokensOrHashes`, `refusesWhatItCannotDoSafely`.
  - `migratesAFreshDatabaseFirstAndStartsNoWebServer`: a fresh container, with `server.port` pointing at a port the test keeps bound.
  - `TokenCliTest` (13 usage errors → exit 2 before any context).
- **last_used_at:** `lastUsedAtIsWrittenAtMostOncePerMinute`: the row's `xmin` does not change across requests within the minute; 50 s old → unchanged; 61 s old → updated. Also `ApiTokensTest.lastUsedIsTouchedOnlyWhenUnsetOrAMinuteOld`.
- **Logs:** `ApiTokenLogSafetyIntegrationTest` (security, web, JDBC and app loggers at TRACE: 200, 403, 401 unknown, 401 revoked, 400, and a CLI create; neither the tokens nor their random parts appear) and `ApiTokenAuthenticationFilterTest.databaseFailureIs503AndLogsNoToken`.

### 4. Decisions (for review)

1. **SHA-256, not bcrypt.** With 256 bits of entropy brute force is not feasible. An exact match on a unique hash is one indexed lookup per request.
2. **Validity in one SQL query, using the database clock.** Unknown, revoked, expired and inactive all return "no row". The 401 cannot leak which one it was, and the app server's clock does not matter.
3. **The filter never rejects by itself.** An invalid token only leaves the request anonymous; the authorization rules decide. This keeps the public health endpoints working with a bad header and gives one 401 path, the entry point.
4. **Hierarchy by granting reachable roles** instead of a `RoleHierarchy` bean: explicit, and the same authorities feed Actuator's `roles: ADMIN` check.
5. **`actor` refused even when `null`** (`@JsonAnySetter` sees the key). Other unknown fields are still ignored, as before.
6. **Approve/reject body optional.** With `actor` gone, an approval of a LOW/MEDIUM action has nothing to send. Before, a missing body was a 400 because `actor` was required.
7. **CLI in the same jar with `WebApplicationType.NONE`**, rather than a separate Spring profile or HTTP endpoint. There is no unauthenticated bootstrap endpoint, and the first ADMIN token can only be created by someone with shell access to the deployment.
8. **`create-token` never changes an existing user's role** (mismatch → exit 1). Role changes are deliberately not part of this task.
9. **Tests:** integration tests get a default ADMIN token through a `MockMvcBuilderCustomizer`, so the old tests needed no per-request header. The security tests build their own MockMvc with the real filter chain and no default header. CLI tests start the CLI context from `CliTestApplication`: the same scan as `CoreApiApplication`, minus `@TestConfiguration` classes, which a plain `SpringApplication` would otherwise pick up from the test classpath.

### 5. Smoke test on the local stack (run by the user)

The core-api image was rebuilt and tokens were created with the CLI (`docker compose ... run --rm core-api create-token ...`). All 11 checks passed. No token or token prefix is recorded here.

| # | Check | Result |
|---|-------|--------|
| 1 | `create-token` for three users: `firman` (ADMIN), `viewer-demo` (VIEWER), `alertmanager` (INGEST); `list-tokens` | Tokens created; the list shows prefixes only, never a token |
| 2 | `GET /actuator/health/readiness` without a token | 200 |
| 3 | `POST /api/v1/incidents` without a token and with a fake token | 401 both |
| 4 | `POST /api/v1/incidents` with the VIEWER token | 403 |
| 5 | `POST /api/v1/incidents` with the INGEST token | 201 |
| 6 | `GET` with the INGEST token | 403 |
| 7 | `GET` with the VIEWER and ADMIN tokens | 200 |
| 8 | approve with the VIEWER token | 403 |
| 9 | approve with `"actor"` in the body | 400 |
| 10 | approve with the ADMIN token | 200. Audit log of the incident: `PROPOSED`, `PROPOSED`, `APPROVED` (actor `firman`, taken from the token), `EXECUTION_STARTED`, `EXECUTION_SUCCEEDED` |
| 11 | `revoke-token` for the VIEWER token, then a request with it | 401 |

Cleanup: the smoke-test VIEWER and INGEST tokens were revoked afterwards; the ADMIN token of `firman` stays active.

### 6. Blockers

None.

### 7. Follow-ups (suggested)

- Bootstrap the first ADMIN token on each environment (`docker compose -f infra/docker-compose.yml --profile worker run --rm core-api create-token --user <name> --role ADMIN --name <device>`) after rebuilding the core-api image. Every API client (curl scripts, alert sources) now needs a token. Alert sources should get an `INGEST` token.
- Per-risk approval rules (e.g. a second approver for HIGH) before any real executor.
- OAuth 2.0 / OIDC (Keycloak or another IdP) as a resource server: upgrade path in `docs/architecture.md` → "Authentication and authorization".
- Optional: CLI commands to deactivate a user or change a role; a metric for 401/403 rates.

## Task 005b: simulated execution of APPROVED remediation proposals

Date: 2026-12-11 · Status: **Implemented and validated. Docker Desktop was running and all suites are green with 0 skipped tests. Not committed, not pushed (review pending).** No code touches real infrastructure: no subprocess, no Docker/Kubernetes SDK, no HTTP call to an external system. `infra/.env` and `graphify-out/` were not touched, and `enqueue_approved --apply` was not run against the local database. No secret value appears in this report.

### 1. Change

- **core-api, approval → outbox event:**
  - `RemediationService.approve` now writes the `remediation.approved` outbox event in the same transaction as the conditional status UPDATE and the `APPROVED` audit row.
  - `RemediationEvents` holds the envelope and the payload record: `proposalId`, `incidentId`, `actionType`, `parameters`, `riskLevel`, `approvedBy`, `approvedAt`. The eventId is the envelope's; `occurredAt` = `approvedAt` = `decided_at`.
  - Reject and expiry write no event.
  - `OutboxPublisher` is unchanged: the stream key is the event type, so the event lands in its own stream `remediation.approved` and `incident.created` is untouched.
- **core-api, read-only endpoint `GET /api/v1/remediations/{id}/execution`:**
  - 200 with the execution;
  - 404 `Remediation execution not found` while none exists, 404 `Remediation proposal not found` for an unknown proposal.
  - Other endpoint contracts are unchanged.
- **Flyway V6 `remediation_executions`:**
  - Columns: `id`, `proposal_id` (FK, UNIQUE), `event_id` (UNIQUE), `status` RUNNING|SUCCEEDED|FAILED (CHECK), `executor`, `result` JSONB, `error` TEXT, `started_at`, `finished_at`, `created_at`, `updated_at`.
  - CHECKs: `finished_at` NULL exactly while RUNNING; `result` only for SUCCEEDED (and required); `error` exactly for FAILED (1..2000); `finished_at >= started_at`.
  - V1–V5 are unchanged.
- **Worker, new consumer** (`remediation_executor.py`, `execution_store.py`):
  - Stream `remediation.approved`, group `remediation-executors`, dead-letter `remediation.approved.dead-letter`.
  - Runs in the same process as the incident consumer, each in its own thread with its own Redis client and PostgreSQL pool. If either loop ends, both stop and Compose restarts the worker.
  - The run loop (readiness gate, Redis/PostgreSQL backoff, `XAUTOCLAIM`) was extracted unchanged into `ReconnectingConsumer` and is shared by both consumers. The existing consumer tests pass without changes.
  - Per entry:
    1. Invalid envelope/payload → dead-letter + XACK.
    2. Redis lock per proposal.
    3. One transaction under the proposal's row lock:
       - execution already SUCCEEDED/FAILED → XACK;
       - stale RUNNING → FAILED `interrupted; manual review required` + audit `EXECUTION_FAILED` + XACK, **never re-run**;
       - not APPROVED / catalog failure / event ≠ stored proposal → audit `EXECUTION_REFUSED` + dead-letter;
       - otherwise INSERT RUNNING + audit `EXECUTION_STARTED`, committed **before** the executor runs.
    4. Executor.
    5. SUCCEEDED/FAILED + audit, in one transaction, then XACK.
  - Audit actor: `remediation-executor`.
- **Executor** (`executor.py`):
  - The `RemediationExecutor` protocol and `SimulatedExecutor` (`simulated-v1`), deterministic per action, e.g. `ROLLBACK_DEPLOYMENT` → `{"rolledBackTo": "previous"}`.
  - `REMEDIATION_EXECUTOR` accepts only `simulated`; any other value stops the worker at startup with `agent-worker: invalid configuration: REMEDIATION_EXECUTOR must be one of ('simulated',) ...` (exit 2).
  - `SIMULATED_EXECUTOR_FAIL_ACTIONS` (comma-separated, validated against the catalog, default empty).
  - Both settings were added to `docker-compose.yml` and `infra/.env.example` (non-secret values).
- **Health:** `python -m agent_worker.health` checks both consumer groups and the tables of V3, V5 and V6.
- **Enqueue command** `python -m agent_worker.enqueue_approved` (dry-run by default, `--apply`):
  - It targets APPROVED proposals that have neither an execution nor a `remediation.approved` outbox row.
  - `--apply` writes, per proposal and in its own transaction under the row lock, the same envelope to `outbox_events` (never straight to Redis) plus an audit row `EXECUTION_ENQUEUED` by `enqueue-approved`.
  - The eventId is UUID5 of the proposal id, so it is idempotent, also when run concurrently.
- **Docs:** README.md, apps/ai-agent-worker/README.md and docs/architecture.md were updated. Two stale "V1..V3" mentions in README were corrected to V1..V6.

### 2. Design decisions (for review)

1. **Claim before execution, never re-run.** `UNIQUE(proposal_id)` and a RUNNING row committed before the executor runs give at-most-once execution per proposal.
   - A RUNNING row found later means "unknown whether it ran", so it is closed as FAILED for manual review instead of being retried.
   - Consequence: if PostgreSQL fails after the executor ran but before the result is stored, that result is lost to manual review rather than repeated. This is acceptable for a simulated executor; a real one would need per-action idempotency keys at the target.
2. **Redis lock per proposal on top of the row lock.** The row lock serializes decisions. The Redis lock (TTL `LOCK_TTL_MS`) keeps a concurrent second delivery from mistaking an in-flight RUNNING row for a crashed one. This relies on the executor finishing well within the lock TTL, which the simulated executor does.
3. **PostgreSQL is the source of truth for the execution, not the event.**
   - The executor runs the stored proposal's action and parameters.
   - The event must match the stored row (incidentId, actionType, parameters, riskLevel, approvedBy), and the stored row is re-checked against the catalog (risk and parameters, `targetService` = the incident's `serviceName`). A mismatch is refused.
4. **Refusals are audited and dead-lettered.**
   - An unknown proposal gets an audit row with `incident_id` NULL; the entity is the event's proposalId.
   - Purely malformed events are only dead-lettered, because there is no trustworthy proposal to audit.
5. **One process, two threads** rather than a second Compose service. This keeps one image, one healthcheck and one set of settings. The streams, consumer groups, dead-letter streams, Redis clients and pools are all separate.
6. **Enqueue command in the worker, not core-api.**
   - Why: it is an operator command with a dry-run, like `backfill`, and a core-api endpoint for it would be unauthenticated.
   - Cost: a second writer of the envelope. It is pinned by a test comparing the payload field names with the Java record, and by an end-to-end test (queued row → published like `OutboxPublisher` → executed).
7. **Invalid configuration now exits cleanly with code 2** for every setting (one stderr line instead of a traceback). Before, a bad value also stopped startup, but with a Python traceback.

### 3. Validation (Docker Desktop running)

| Check | Result |
|-------|--------|
| `docker compose -f infra/docker-compose.yml config -q` | OK |
| `docker compose -f infra/docker-compose.yml --profile worker --profile ai config -q` | OK (the worker gets `REMEDIATION_EXECUTOR=simulated`, empty fail list) |
| `cd apps/core-api && mvn -B test` | **107 tests, 0 failures, 0 errors, 0 skipped** (99 before + 8) |
| `cd apps/ai-agent-worker && .venv/Scripts/python -m pytest` | **560 passed, 0 skipped** (498 before + 62) |
| `check_test_reports.py` with every `--expect` of `ci.yml` | OK, including the new `RemediationExecutionIntegrationTest=6`, `tests.test_remediation_execution_persistence=14`, `tests.test_enqueue_approved=5` |
| `python -m agent_worker.enqueue_approved` (dry-run, local DB) | Exit 1: `relation "remediation_executions" does not exist; core-api must apply the Flyway migrations (V5, V6)`. The running core-api container is the Task 005a image (Flyway at V5). A read-only query shows what the dry-run will list once V6 is applied: **1 proposal**, `7b219a19-e9ab-42c6-90cc-888511714379`, `ROLLBACK_DEPLOYMENT`, HIGH, approved by `firman` (the Task 005a smoke test). |
| Worker startup with `REMEDIATION_EXECUTOR=kubectl` | Exit 2 with the message above |
| Secret scan of the diff | 0 key patterns; the three keys in `.env.example` stay empty |

New tests:

- **Java:**
  - `RemediationExecutionIntegrationTest` (6) covers:
    - exactly one outbox event per approval (and none for a second approve or a later reject);
    - none for reject, expiry, a HIGH approval without reason, or a catalog failure;
    - publishing to `remediation.approved` with `incident.created` unaffected;
    - the execution endpoint;
    - the V6 constraints.
  - `RemediationControllerTest` +2: the execution endpoint returns 200 and both 404s.
  - `RemediationIntegrationTest`: the concurrent double approval now also asserts exactly one outbox event.
- **Python:**
  - `test_remediation_executor.py` (43) covers:
    - the simulated results;
    - settings and startup failure;
    - the compose/.env.example defaults;
    - the Java record contract;
    - the refusal rules;
    - invalid events dead-lettered without touching the database;
    - Redis and PostgreSQL outages leaving the event pending with the executor uncalled;
    - the two-thread run loop;
    - the static check: no `subprocess`/`docker`/`kubernetes` (and similar) imports or `os.system` calls in the package, no network client on the execution path.
  - `test_remediation_execution_persistence.py` (14, Testcontainers V1..V6) covers:
    - SUCCEEDED with 2 audit rows;
    - FAILED via `SIMULATED_EXECUTOR_FAIL_ACTIONS`;
    - duplicates executed once;
    - stale RUNNING → interrupted, executor not called;
    - PROPOSED/REJECTED/EXPIRED and catalog-invalid proposals dead-lettered;
    - event mismatch and unknown proposal;
    - PostgreSQL down → pending, executor not called;
    - the claim visible to other connections before the executor runs;
    - an eventId reused across proposals;
    - readiness without V6.
  - `test_enqueue_approved.py` (5, Testcontainers) covers: the dry-run writes nothing; `--apply` writes outbox + audit and a second run queues 0; a proposal that stopped qualifying is skipped; the queued event is executed end to end; PostgreSQL down → exit 1.
- **Adjusted:** `test_persistence.py` now has `LATEST_MIGRATION = 6`.

### 4. Blockers / open points

- No blockers.
- **Deploy order:** rebuild and start core-api first so Flyway applies V6. Until then the new worker reports not ready and waits, and the dry-run above fails with the message shown.
- **After deploying:** run `python -m agent_worker.enqueue_approved` (dry-run), then `--apply` once, to queue the one proposal approved before this task. Not done here, as requested.
- **No authentication yet:** `actor` comes from the request body. This is acceptable only because the executor is simulated, and must be fixed before any real executor.

### 5. Smoke test on the local stack with real DeepSeek (run by the user after deployment)

No secret value appears here. `infra/.env` was not changed.

- **Enqueue path** (old proposal `7b219a19`, `ROLLBACK_DEPLOYMENT`, `checkout`):
  - dry-run listed 1 proposal; `--apply` gave `queued=1`; a second `--apply` gave `queued=0` (idempotent);
  - execution `SUCCEEDED`, executor `simulated-v1`, result `rolledBackTo=previous`.
- **Direct approval path** (incident "payments OOMKilled after deploy v3.2.0"):
  - 2 proposals: `NOTIFY_ONCALL` (LOW) and `ROLLBACK_DEPLOYMENT` (HIGH);
  - approving `NOTIFY_ONCALL` → execution `SUCCEEDED`, `simulated-v1`, result `notified=oncall`;
  - audit log: `PROPOSED`, `PROPOSED`, `APPROVED` (firman), `EXECUTION_STARTED`, `EXECUTION_SUCCEEDED` (`remediation-executor`);
  - `ROLLBACK_DEPLOYMENT` stayed `PROPOSED` and was not executed.
- **README follow-up:** in Windows PowerShell 5.1, `Invoke-RestMethod` returns a JSON array as one object. README had no PowerShell examples yet. A PowerShell block was added to "Remediation execution (simulated)": the remediations list and the audit log are piped through `| ForEach-Object { $_ }`.
- The commit is "feat: execute approved remediations with simulated executor". Its hash and the git status are in the final answer of this task.

## Task 005a: remediation proposals with human approval and audit log

Date: 2026-12-11 · Status: **Implemented and validated. Docker Desktop was running and all suites are green with 0 skipped tests. Not committed, not pushed (review pending).** Nothing is executed in this task: an approval only records the decision. `infra/.env` and `graphify-out/` were not touched. No secret value appears in this report.

### 1. Change

- **Catalog (allowlist), defined in code on both sides:**
  - `RemediationAction.java` (core-api) and `agent_worker/remediation.py` (worker) hold the same catalog:
    - `RESTART_SERVICE` (MEDIUM);
    - `SCALE_UP` (MEDIUM; `replicas` integer 1..10);
    - `ROLLBACK_DEPLOYMENT` (HIGH);
    - `CLEAR_CACHE` (LOW);
    - `NOTIFY_ONCALL` (LOW).
  - Every action requires `targetService` equal to the incident's `serviceName`. The listed parameters are required; other keys are refused. Booleans and decimals are not integers.
  - Both sides apply the same rules with the same messages.
  - `test_java_catalog_equals_python_catalog` parses the Java enum (one constant per line, a documented format) and compares it with the Python catalog. `test_v5_check_constraints_list_the_catalog` compares both with the V5 CHECK constraints.
  - A mutation check on a temporary copy confirmed that a changed risk, a changed range, an added action and an unparsable line are all detected.
- **Flyway V5** (`V5__create_remediation_proposals_and_audit_logs.sql`); V1–V4 are unchanged.
  - `remediation_proposals`:
    - all requested columns; FKs to `incidents` and `investigations`;
    - `UNIQUE (investigation_id, action_type)`;
    - CHECKs on action type, risk level, status, `parameters` being an object, rationale length, decision consistency (actor/time exactly for APPROVED/REJECTED; REJECTED needs a reason) and `expires_at > created_at`.
  - `audit_logs`:
    - `id BIGINT IDENTITY`, `incident_id` (FK, nullable), `entity_type`, `entity_id`, `action`, `actor`, `details JSONB`, `created_at`;
    - append-only: the code only inserts, and a trigger refuses UPDATE and DELETE.
- **Worker:**
  - Schema and prompt:
    - optional `proposedActions` in the AI schema;
    - prompt `v3` lists the catalog, generated from `CATALOG`.
  - Item-by-item validation: an unknown action, invalid parameters, a wrong shape, a duplicate, an empty or over-long rationale, or an item beyond the third is dropped. Each dropped item is logged as `proposed action dropped event_id=… item N: <rule>`, without model text. The investigation stays `COMPLETED`.
  - Rationales are redacted. A rationale that repeats the system prompt rejects the whole answer, like any other leak.
  - `save()` writes the investigation, its proposals and one `audit_logs` row each (actor `ai-agent-worker`) in one transaction. Proposals are written only when the investigation was created.
  - New setting `REMEDIATION_PROPOSAL_TTL_HOURS` (default 24, 1..720), in Compose and `.env.example`.
  - Readiness now also requires the V5 tables.
  - The placeholder and the fallback never propose.
  - Sanitizer, cooldown, retry limit and `ai_usage` are unchanged.
- **core-api** (package `remediation`): `GET /api/v1/incidents/{id}/remediations`, `POST /api/v1/remediations/{id}/approve|reject` (body `{actor, reason}`), `GET /api/v1/incidents/{id}/audit-log`. The existing incident, investigation and ai-usage endpoints are unchanged.
- **CI:** `--expect RemediationIntegrationTest=12` and `--expect tests.test_remediation_persistence=10`.
- **Docs:** README (section, endpoints, catalog, the demo-only actor warning, test counts), worker README, `docs/architecture.md` (V5 schema, decision flow, no-auth note, roadmap).

### 2. Design decisions (for review)

1. **Retries cannot duplicate.** Proposals are inserted only if the investigation row was inserted (`ON CONFLICT DO NOTHING RETURNING id`). `UNIQUE (investigation_id, action_type)` with `ON CONFLICT DO NOTHING` is the second guard. A proposal the database refuses rolls the investigation back too; the event is dead-lettered as `unstorable`.
2. **Proposals never fail an investigation.** This covers a bad item, more than 3 items, or a non-array value. The only exception is a prompt leak in a rationale, which is treated as a successful injection.
3. **The risk level comes from the catalog, never from the model.** A model-supplied `riskLevel` key makes the item invalid. On approval, core-api requires a reason if either the catalog or the stored row says HIGH.
4. **Expiry:**
   - The worker sets `expires_at` with the database clock; core-api compares with the database clock in the conditional UPDATE.
   - Reads report an expired PROPOSED row as `EXPIRED` without writing anything.
   - The first approve or reject attempt after expiry marks it `EXPIRED` in the table, with an audit row by `core-api` (`attemptedBy`, `attemptedDecision`), and answers 409. That transaction is committed through `noRollbackFor`.
   - There is no background job yet.
5. **Concurrency:** `UPDATE … WHERE id = ? AND status = 'PROPOSED' AND expires_at > now()`.
   - The second of two concurrent approvals waits on the row lock, re-checks the condition, changes nothing and answers 409.
   - The test makes the race real: it holds the row lock until both requests are waiting in PostgreSQL on that UPDATE, then releases it.
6. **Approval re-validates** the stored parameters against the Java catalog and the incident's `serviceName`; a mismatch answers 409 `Remediation proposal not valid`. Rejecting such a proposal is still allowed.
7. **`audit_logs.id` is an identity column, not a UUID.** Rows written in one transaction share `created_at`, so the identity gives the history a stable order.
8. **Order of checks on a decision:** blank actor 400 → unknown proposal 404 → missing reason 400 → (approve) catalog check 409 → conditional UPDATE → 409 already decided / expired. A reject without a reason on an already decided proposal therefore answers 400, not 409.
9. **No authentication.** `actor` comes from the body (trimmed, max 100 chars). This is documented in README and architecture as demo-only.

### 3. Validation (Docker Desktop running)

| Check | Result |
|-------|--------|
| `docker compose -f infra/docker-compose.yml config -q` | OK |
| `docker compose -f infra/docker-compose.yml --profile worker --profile ai config -q` | OK; the worker gets `REMEDIATION_PROPOSAL_TTL_HOURS=24` |
| `cd apps/core-api && mvn -B test` | **99 tests, 99 passed, 0 failed, 0 skipped** (57 before + 42 new) |
| `cd apps/ai-agent-worker && .venv/Scripts/python -m pytest` | **498 passed, 0 skipped** (426 before + 72 new) |
| `check_test_reports.py` with all CI `--expect` values | all OK, incl. `RemediationIntegrationTest=12`, `tests.test_remediation_persistence=10` |
| Secret scan (working tree vs. real `infra/.env` values) | 0 matches |

New tests:
- `RemediationActionTest` (20 tests).
- `RemediationControllerTest` (10 tests).
- `RemediationIntegrationTest` (12 tests: approve/reject with audit, reject without reason, HIGH without reason, already decided, expired, concurrent double approval 200/409, catalog mismatch, append-only trigger, V5 constraints).
- `tests/test_remediation.py` (62 tests).
- `tests/test_remediation_persistence.py` (10 tests: atomic storage, TTL, retry without duplicates, rollback, every catalog action, append-only, readiness without V5, end-to-end with mocked DeepSeek, placeholder).

No real DeepSeek or Gemini call is made; LiteLLM is mocked.

Existing tests adjusted:
- `tests/test_persistence.py` now applies all migrations (readiness requires V5).
- `tests/test_backfill.py` drops `investigations` with `CASCADE`, because V5 references that table.

### 4. Blockers / open points

- No blockers.
- To deploy, core-api must start once so Flyway applies V5. Until then the worker reports not ready and waits.
- Deployed workers use prompt `v3`. The smoke test with real DeepSeek is below.

### 5. Smoke test with real DeepSeek (run by the user after deployment)

No secret value appears here. `infra/.env` was not changed.

- Incident "checkout pods OOMKilled after deploy v2.14.0" → investigation `COMPLETED` (P1, availability, `processor_version = litellm:deepseek/deepseek-flash`).
- 1 proposal: `ROLLBACK_DEPLOYMENT`, risk `HIGH`, `targetService=checkout`, status `PROPOSED`.
- Approve (HIGH) without `reason` → 400.
- Approve with `reason` → 200, `APPROVED`, `decidedBy=firman`.
- Second approve → 409; reject after approve → 409.
- `GET /audit-log`: 2 rows (`PROPOSED` by `ai-agent-worker`, `APPROVED` by `firman`). Failed attempts are not recorded.
- The commit is "feat: AI remediation proposals with human approval and audit log". Its hash and the git status are in the final answer of this task.

## Commit: AI usage accounting (smoke test, peak prices)

Date: 2026-12-11 · No secret value appears in this report. `infra/.env` was not changed.

- **Smoke test with real DeepSeek** (run by the user after deployment):
  - 1 request, outcome `SUCCESS`, 861 tokens, latency 4016 ms.
  - Estimated cost $0.000487, checked by hand against the peak prices.
  - The `ai_usage` row, the cost estimate and `GET /api/v1/ai-usage/summary` work end to end against the live gateway.
- **Reviewer change:** `infra/.env.example` now ships the deepseek-flash **peak** prices: `AI_PRICE_INPUT_PER_MTOK_USD=0.3`, `AI_PRICE_CACHED_INPUT_PER_MTOK_USD=0.006`, `AI_PRICE_OUTPUT_PER_MTOK_USD=1.2`.
  - These are not secrets.
  - A comment was added: they are peak prices, so the estimate is an upper bound; off-peak prices are 0.15 / 0.003 / 0.6.
  - README, worker README and architecture now say so. The code still has no price defaults.
  - `test_env_example_lists_valid_peak_prices` replaces the old "empty" check: the values must parse to these prices, and `Settings.from_env({})` must still have no prices.
- Validation results, the commit hash and the git status are listed in the final answer of this task. The commit is "feat: AI usage accounting with token, latency and cost summary".

## AI usage accounting: tokens, latency and cost

Date: 2026-12-11 · Status: **Implemented and validated. Docker Desktop was running and all suites are green with 0 skipped tests. Not committed, not pushed (review pending).** Before starting, the previously modified report was committed on its own as `7283b61 docs: update claude report`; that commit is not pushed. `infra/.env` and `graphify-out/` were not touched. No secret value appears in this report.

### 1. Change

- **Flyway V4** (`V4__create_ai_usage.sql`) creates table `ai_usage`.
  - Columns: UUID PK, `event_id`, `incident_id` (FK to `incidents`), provider, model, outcome, http_status, token columns including `cached_prompt_tokens`, `latency_ms`, `estimated_cost_usd NUMERIC(12,6)`, `created_at`.
  - CHECK constraints: outcome is one of four values, HTTP status is 100–599, tokens, latency and cost are ≥ 0.
  - Indexes on `created_at` and `incident_id`.
  - V1–V3 and `investigations` are unchanged.
- **Worker: new module `ai_usage.py`.**
  - `parse_usage` reads the response's `usage`; missing or malformed values become NULL. Cached prompt tokens come from DeepSeek's `prompt_cache_hit_tokens`, else from `prompt_tokens_details.cached_tokens`.
  - `Pricing.estimate` computes the cost. It is NULL without input and output prices or without token counts. Without a cached price, cache hits are priced as normal input, which gives an upper bound.
  - `PostgresUsageRepository` writes the rows.
  - `BestEffortUsageRecorder` never raises. It logs at most one WARNING per 5 minutes, with the error class and the first line only.
- **Worker: `ai_processor.py`.**
  - `LiteLlmClient.complete()` returns the content, the usage and the HTTP status. Its errors carry `http_status` and `timed_out`, plus the usage for invalid output.
  - `LiteLlmInvestigationProcessor` measures latency and records exactly one row per request: `SUCCESS`, `INVALID_OUTPUT`, `HTTP_ERROR` (including 402, 429, 503, connection errors and malformed bodies) or `TIMEOUT`.
  - Any recorder it is given is wrapped as best effort.
  - Nothing is recorded during a cooldown, for the placeholder, or for a fallback answer.
- **Configuration**
  - `AI_PRICE_INPUT_PER_MTOK_USD`, `AI_PRICE_CACHED_INPUT_PER_MTOK_USD` and `AI_PRICE_OUTPUT_PER_MTOK_USD` were added to `config.py` (validated at startup), Compose (worker only) and `.env.example`. The code has no price defaults. After review, `.env.example` ships the deepseek-flash **peak** prices 0.3 / 0.006 / 1.2 (an upper bound; off-peak 0.15 / 0.003 / 0.6), with a comment pointing to the pricing page. Prices are not secrets.
  - `main.py` wires `BestEffortUsageRecorder(PostgresUsageRepository(pool))` and logs whether the cost estimate is on.
- **core-api: package `aiusage`** (read-only, plain SQL)
  - New endpoint `GET /api/v1/ai-usage/summary?from=&to=`. The window is `[from, to)`, as ISO-8601 timestamps with offset. The default is the last 24 hours and the maximum 31 days. Invalid input answers 400 `Invalid time range`.
  - The response holds totals, all four outcome counts, tokens, average and p95 latency, the estimated cost with the number of requests it covers, and the same figures per provider/model.
  - The incident and investigation endpoints are unchanged.
- **CI:** `--expect AiUsageIntegrationTest=7` (Java) and `--expect tests.test_ai_usage_persistence=11` (Python).
- **Docs:** `README.md`, `apps/ai-agent-worker/README.md`, `docs/architecture.md` (V4 schema and the "AI usage accounting" section).

### 2. Tests

No real DeepSeek or Gemini request is made: the gateway is mocked, and real HTTP is blocked in all tests.

- **`tests/test_ai_usage.py`** (48 tests)
  - Usage parsing: the DeepSeek and OpenAI cache fields, a missing `usage`, malformed values.
  - Cost: cached prices, the fallback to the input price, NULL cases, rounding, price validation.
  - One row per outcome: success; no usage (NULL tokens and cost); invalid output (4 kinds); 402, 429, 503, timeout, connection error and malformed body.
  - No rows during a cooldown, for the placeholder, or for a fallback answer.
  - A recorder that always fails changes nothing: the success is still acknowledged, invalid output still counts exactly one attempt and is dead-lettered at the limit, and a 503 is still deferred with 0 attempts.
  - Warnings are rate limited and contain the first line only.
  - Logs and rows contain no key, prompt, answer or payload.
  - `.env.example` lists the price variables. After review, the test checks that they parse to the peak prices and that the code still has no price defaults.
- **`tests/test_ai_usage_persistence.py`** (11 tests, Testcontainers, V1..V4)
  - The INSERT matches the V4 schema, with NULLs for unknown values.
  - CHECK constraints, the FK and the indexes.
  - End to end: a 429 then a success gives an `HTTP_ERROR` row and a `SUCCESS` row plus a `COMPLETED` investigation.
  - With only V1..V3 applied, the worker still completes the investigation and logs an `UndefinedTable` warning.
- **`AiUsageControllerTest`** (11 tests, `@WebMvcTest`, fixed clock): the 24-hour default, explicit windows and offsets, `from` only; invalid format, inverted or empty window and more than 31 days return 400; exactly 31 days is accepted.
- **`AiUsageIntegrationTest`** (7 tests, Testcontainers)
  - An empty window returns zeros and NULLs.
  - Totals, outcomes, tokens, average and p95 latency (`percentile_cont`), cost and per-model figures are correct.
  - The half-open window filter works.
  - 400 for an invalid range.
  - CHECK and FK violations are rejected.
  - The investigation endpoint is unchanged.

### 3. Validation

| Command | Result |
|---|---|
| `docker compose -f infra/docker-compose.yml config -q` | OK |
| `docker compose -f infra/docker-compose.yml --profile worker --profile ai config -q` | OK |
| `mvn -B test` | BUILD SUCCESS, **57 tests, 0 failures, 0 errors, 0 skipped** (was 39) |
| `.venv/Scripts/python -m pytest` | **426 passed, 0 skipped** (was 367) |
| `check_test_reports.py` (all CI expectations) | Java: `AiUsageIntegrationTest` 7, `InvestigationIntegrationTest` 9, and the others; Python: `test_ai_usage_persistence` 11, `test_deepseek_provider` 29, `test_ai_cooldown` 63, `test_ai_eval` 34, `test_backfill` 13, `test_persistence` 11 |

### 4. Notes and open points

- **Deployment order:** V4 is applied when core-api starts. Rebuild both services (`up -d --build core-api ai-agent-worker`). Compose starts the worker after core-api is healthy, so V4 exists first. If the worker ever runs without V4, investigations continue and only a rate-limited warning is logged.
- **Prices:** `.env.example` now carries the peak prices. Each environment sets its own values in `infra/.env`; without them `estimated_cost_usd` stays NULL.
- **Not verified live:** whether LiteLLM v1.112.3 passes DeepSeek's `prompt_cache_hit_tokens` through, or only `prompt_tokens_details.cached_tokens`. Both forms are read. A real request after deployment will show which one arrives.

## Commit: AI cooldown + DeepSeek provider

Date: 2026-12-11 · Status: **Committed and pushed to `origin main`.** No secret value appears in this report. `infra/.env` was not changed and was not staged.

- **Commit:** `ff8ae41c994953556424efe5c559f7b76a0336be`, "feat(worker): exponential AI cooldown and DeepSeek provider via LiteLLM". 16 files, +1513/−76. Pushed `497799f..ff8ae41`.
- **One commit instead of two:** the cooldown and the DeepSeek changes overlap in the same files (`config.py`, `main.py`, `ai_processor.py`, `docker-compose.yml`, `.env.example`, `ci.yml`, docs). Splitting them would have meant an intermediate state that was never tested. Both changes are described in the commit body.
- **DeepSeek smoke test**, done by the user before this commit: HTTP 200, investigation `COMPLETED`, `processor_version = litellm:deepseek/deepseek-flash`.
- **Cleanup in this commit**
  - `restart: unless-stopped` added to `postgres` and `redis`. All five services now restart with Docker Desktop.
  - `PROCESSOR_MODE=ai` is the documented value. The legacy `gemini` is normalized to `ai` in `Settings`, so the worker logs `mode=ai provider=deepseek` plus a one-line hint, instead of `mode=gemini provider=deepseek`.
  - New `main.log_startup()`. Three new tests: `test_deepseek_provider` now has 29.
  - `README.md`, the worker README and `.env.example` were updated.
- **Validation** (Docker Desktop running)
  - Compose config: OK for the default profile and for `worker` + `ai`.
  - `mvn -B test`: 39 tests, 0 failures, 0 skipped.
  - pytest: **367 passed, 0 skipped**.
  - Report checks: `InvestigationIntegrationTest` 9, `test_persistence` 11, `test_backfill` 13, `test_ai_eval` 34, `test_ai_cooldown` 63, `test_deepseek_provider` 29.
- **Audit**
  - `git diff --cached --check` is clean.
  - No `infra/.env`, `graphify-out/`, `.venv/`, `target/`, cache or test-result files were staged.
  - `.env.example` has empty `GEMINI_API_KEY=`, `DEEPSEEK_API_KEY=` and `LITELLM_MASTER_KEY=`.
  - The staged blobs were compared with the three real local keys (Gemini, DeepSeek, master key): 0 matches.
- **Left to the user:** in `infra/.env`, replace `PROCESSOR_MODE=gemini` with `PROCESSOR_MODE=ai`. The current value keeps working as an alias.

## DeepSeek Flash as an AI provider

Date: 2026-12-10 · Status: **Implemented and validated. All suites are green with 0 skipped tests. Not committed, not pushed.** No secret value appears in this report. `infra/.env` was only read: key names and lengths, plus the non-secret settings `PROCESSOR_MODE`, `AI_PROVIDER` and `DEEPSEEK_MODEL`. It was not changed.

### 1. Change

- **Provider selection**
  - New `AI_PROVIDER` setting: `gemini` (default) or `deepseek`.
  - New `DEEPSEEK_MODEL` setting. A `deepseek/` prefix is accepted.
  - `PROCESSOR_MODE` now accepts `ai`. `gemini` stays valid as an alias of `ai`, so existing configurations keep working.
  - Only the active provider's model ID is required.
  - The LiteLLM model is `<provider>/<model>`, locally `deepseek/deepseek-flash`.
- **Processors** (`ai_processor.py`)
  - New provider-neutral `LiteLlmInvestigationProcessor`.
  - `DeepSeekInvestigationProcessor` and `GeminiInvestigationProcessor` are thin subclasses of it.
  - `processor_version` is `litellm:deepseek/deepseek-flash`.
  - `build_processor` chooses the processor through `PROVIDER_PROCESSORS`; it is still wrapped by the cooldown gate and the optional fallback.
- **Gateway**
  - `infra/litellm/config.yaml` routes `deepseek/*` with `api_key: os.environ/DEEPSEEK_API_KEY`, next to `gemini/*`.
  - Compose passes `DEEPSEEK_API_KEY` to the `litellm` service only, and logs a startup warning when it is missing.
  - The worker receives only `AI_PROVIDER`, `DEEPSEEK_MODEL`, `GEMINI_MODEL` and `LITELLM_MASTER_KEY`.
- **`.env.example`** sets `AI_PROVIDER=deepseek` and `DEEPSEEK_MODEL=deepseek-flash`. `DEEPSEEK_API_KEY=`, `GEMINI_API_KEY=` and `LITELLM_MASTER_KEY=` are empty.
- **Unchanged for both providers:** sanitizer, prompt, strict schema, retry limit and dead-letter, AI cooldown, fallback, log rules.
- **CI**
  - The compose job now checks the resolved config: provider keys are passed to `litellm` only, never to the worker.
  - The Python report check also expects `tests.test_deepseek_provider=26`.
- **Docs:** `README.md`, `apps/ai-agent-worker/README.md`, `docs/architecture.md`.

### 2. Tests (`tests/test_deepseek_provider.py`, 26 tests)

All tests use a mocked gateway with no real request. Fake keys are built at runtime.

- Settings: model resolution, prefix handling, the legacy mode alias, Gemini as default, validation errors, and settings that never hold a provider key.
- Wiring: DeepSeek behind the cooldown gate, with and without the fallback. Gemini is still supported.
- Request: model `deepseek/deepseek-flash` with the master key header. The context is sanitized: the fake key, the e-mail address and the IP are redacted. The body is identical to the Gemini request except for `model`.
- Consumer:
  - A valid answer is stored as `COMPLETED` with the DeepSeek `processor_version`.
  - Invalid output (not JSON, P0, confidence 1.5, an extra field) reaches the retry limit and becomes `FAILED` + dead-letter.
  - A 429 with `Retry-After` starts a 90 s cooldown and the events stay pending with 0 attempts; recovery stores them.
  - The placeholder fallback works.
  - The logs contain no key, payload secret, prompt or answer.
- Infrastructure: the DeepSeek key appears only in the `litellm` Compose service; the LiteLLM routes exist; `.env.example` keys are empty.

### 3. Validation

| Command | Result |
|---|---|
| `docker compose --env-file infra/.env -f infra/docker-compose.yml config -q` | OK |
| `docker compose --env-file infra/.env -f infra/docker-compose.yml --profile worker --profile ai config -q` | OK |
| CI key check (resolved config) | provider keys: gateway only |
| `mvn -B test` | BUILD SUCCESS, **39 tests, 0 failures, 0 errors, 0 skipped** |
| `python -m pytest` (venv) | **364 passed, 0 skipped** (was 338) |
| `check_test_reports.py` | `test_deepseek_provider` 26, `test_ai_cooldown` 63, `test_ai_eval` 34, `test_backfill` 13, `test_persistence` 11 |
| Secret scan of changed files | 0 real secrets; the pattern hits are variable names, placeholders and fake test values |

### 4. Open points

- **Local configuration:** `infra/.env` currently has no `AI_PROVIDER`, `DEEPSEEK_MODEL` or `DEEPSEEK_API_KEY`, and `PROCESSOR_MODE=gemini`. The stack therefore keeps using Gemini until these lines are added: `AI_PROVIDER=deepseek`, `DEEPSEEK_MODEL=deepseek-flash`, `DEEPSEEK_API_KEY=...`. Rebuild and restart afterwards with `--profile worker --profile ai up -d --build`.
- **Model ID:** public sources name DeepSeek's Flash model `deepseek-v4-flash`. If the DeepSeek API rejects `deepseek-flash`, LiteLLM answers with an HTTP error. The worker treats that as gateway-unavailable (cooldown, events stay pending), so `DEEPSEEK_MODEL` would then need to change. A smoke test with the real key has not been run.

## AI cooldown: exponential backoff for transient LiteLLM/Gemini failures

Date: 2026-12-10 · Status: **Implemented and validated. All suites are green with 0 skipped tests. Not committed, not pushed.** `infra/.env`, `graphify-out/` and the Redis/PostgreSQL data were not touched. No secret value appears in this report.

### 1. Problem

HTTP 429, HTTP 503 and timeouts left the entry pending. It was then reclaimed and retried every `CLAIM_MIN_IDLE_MS` (30 s), and every retry was another Gemini request. Each pending event therefore spent free-tier quota during an outage.

### 2. Change

- **New module `agent_worker/ai_cooldown.py`**
  - `BackoffPolicy` holds the delay formula. `AiCooldown` keeps the shared state in the Redis hash `{KEY_PREFIX}:ai-cooldown`, with the fields `until`, `failures` and `reason`. `reason` holds only the failure class.
  - `CooldownGate` wraps the Gemini processor: `FallbackProcessor` → `CooldownGate` → `GeminiInvestigationProcessor`.
  - While the cooldown is active, the gate raises `AiCooldownActiveError` and sends no request.
  - A transient failure starts or extends the cooldown.
  - The next answer from the model resets the cooldown, whether it is valid or invalid.
- **Delay for consecutive failure *n*** (j is uniform in [0, jitter]):
  - Without a gateway hint: `min(BASE·2^(n-1), MAX) − j`.
  - With a hint: `min(max(hint + j, backoff − j), MAX)`.
  - So a delay never exceeds `MAX`, and a retry never comes before `Retry-After` or `retryDelay`.
- **Retry hints** (`ai_processor.retry_hint`). Sources:
  - the `Retry-After` header, as seconds or as an HTTP date;
  - Gemini's `"retryDelay": "34s"`, also when LiteLLM escapes it inside its own message;
  - "retry in Ns" in the error text.

  Only the number is extracted. A hint of 0 or less, or NaN, is ignored, and every hint is capped at `MAX`.
- **Settings and configuration**
  - New settings: `AI_RETRY_BASE_DELAY_S=30`, `AI_RETRY_MAX_DELAY_S=1800`, `AI_RETRY_JITTER_S=5`. They are validated: 0 < base ≤ max, and 0 ≤ jitter ≤ base.
  - The new settings were added to `config.py`, `infra/docker-compose.yml` and `infra/.env.example`. `infra/.env` was not changed, so the defaults apply.
- **Consumer**
  - `AiCooldownActiveError` refunds the attempt and returns `DEFERRED`, logged at DEBUG.
  - A Redis or PostgreSQL error raised inside the processor (for example while reading the cooldown) now refunds the attempt and goes to the run loop's reconnect backoff. Before this change it would have counted as a processing failure.
- **Unchanged behaviour**
  - Invalid JSON or schema output counts as an attempt and ends in `FAILED` + dead-letter after `MAX_DELIVERY_ATTEMPTS`.
  - `AI_FALLBACK=placeholder` answers at once, now also during a cooldown, without sending a request.
  - The Redis/PostgreSQL retry path is the same.
- **Logs** contain the failure class, the failure count, the delay and the hint only. They never contain keys, prompts, answers or payloads.
- **CI**: the report check now also expects `tests.test_ai_cooldown=63`.
- **Docs**: `README.md`, `apps/ai-agent-worker/README.md`, `docs/architecture.md` (new section "AI cooldown").

### 3. Example retry timeline

Defaults are used, with seeded jitter. The times are computed by `BackoffPolicy` on a simulated clock.

| 503 outage | at t | no AI request for |
|---|---|---|
| failure 1 | 0 s | 28.4 s (backoff 30) |
| failure 2 | 28.4 s | 59.2 s (60) |
| failure 3 | 87.6 s | 116.7 s (120) |
| failure 4 | 204.4 s | 239.6 s (240) |
| failure 5 | 444.0 s | 477.3 s (480) |
| failure 6 | 921.3 s | 958.2 s (960) |
| failure 7+ | 1879.5 s … | ≈ 1800 s each (cap) |

- **429 with hints**: Retry-After 120 gives 122.2 s; a following retryDelay of 45 s gives 59.7 s, because the 60 s backoff is longer than the hint; the third failure, with no hint, gives 119.5 s.
- **Retry timing**: an entry is retried at the first reclaim after the cooldown, which is up to `CLAIM_MIN_IDLE_MS` later.
- **Cost of a long outage**: a 24 h 503 outage with 5 pending events takes about 53 requests, compared with 14 400 without the cooldown.

### 4. Tests (`tests/test_ai_cooldown.py`, 63 tests, fake clock, no real network)

- 429 uses Retry-After, in seconds and as an HTTP date. The hint is capped at the max, and a short hint does not undercut the backoff.
- Gemini retryDelay is found, including the LiteLLM-escaped form.
- 503 follows the exponential sequence 30 → 1800.
- A timeout, a connection error, a 502 and a malformed body each start a cooldown.
- Jitter stays within its bounds: 20 seeds × 14 failure counts, with and without hints.
- During a cooldown no request is sent, including for other events and for a second worker that shares Redis.
- Entries stay pending with 0 attempts used, even over more polls than `MAX_DELIVERY_ATTEMPTS`. Nothing is dead-lettered and no `FAILED` row is written.
- Recovery stores `COMPLETED` investigations, acknowledges the entries and resets the cooldown. A failed probe doubles the cooldown.
- Invalid AI output still follows the normal retry limit, leading to `FAILED` + dead-letter, and starts no cooldown.
- The placeholder fallback works, with no request during the cooldown.
- A Redis error in the gate is treated as an outage, and the attempt is refunded.
- The logs and the cooldown state contain no master key, fake Google key, payload values, prompt or answer.
- Settings defaults and validation are covered, as are the processor wiring and placeholder mode (no cooldown keys).

### 5. Validation

| Command | Result |
|---|---|
| `docker compose --env-file infra/.env -f infra/docker-compose.yml config -q` | OK |
| `docker compose --env-file infra/.env -f infra/docker-compose.yml --profile worker --profile ai config -q` | OK; the worker receives `AI_RETRY_*` = 30 / 1800 / 5 |
| `mvn -B test` | BUILD SUCCESS, **39 tests, 0 failures, 0 errors, 0 skipped** |
| `python -m pytest` (venv) | **338 passed, 0 skipped** (was 275) |
| `check_test_reports.py` | `test_ai_cooldown` 63, `test_ai_eval` 34, `test_backfill` 13, `test_persistence` 11; 0 skipped |

The running worker container still uses the old image until it is rebuilt.

## AI safety hardening of the worker

Date: 2026-12-10 · Status: **Implemented and validated; all suites green with 0 skipped tests. Not committed, not pushed.** `infra/.env` and `graphify-out/` were not touched. No secret value appears in this report.

### 1. What changed

- **Sanitizer** (`apps/ai-agent-worker/src/agent_worker/sanitizer.py`, rewritten). Fixed pipeline *extract → redact → neutralize → clean → truncate*.
  - Redaction now covers: private-key blocks (also unterminated ones and orphaned `END` lines), URL credentials, `Authorization` headers, bearer/basic tokens, JWTs, AWS key IDs and 40-character secrets, Google API keys / OAuth tokens / client secrets, `sk-` keys, GitHub classic and fine-grained tokens, GitLab and Slack tokens, secret-named CLI flags and `key=value` / `key: value` assignments, e-mail addresses, international and local phone numbers, Luhn-checked card numbers, other numbers of 12+ digits, IPv4/IPv6 addresses, and high-entropy strings.
  - Prompt-injection phrases and role/delimiter tags become `[FILTERED]`.
- **Deterministic limits.**
  - Raw payload: 1 MiB; anything larger keeps only its labels.
  - Field lengths: title 300, labels 200/120.
  - Log: the first 20 and the last 20 lines, with a `[… N lines omitted …]` marker; 300 characters per line, 3000 per excerpt.
  - Whole context: 4000 characters.
  - The context carries a `truncated` list naming every field that was cut.
  - Lines are selected before redaction. Redacting a whole large log was too slow, and each selected block is redacted on its own so a secret cannot leak across the cut.
- **Prompt** (`ai_processor.py`, `PROMPT_VERSION = "v2"`).
  - The system prompt is static: no incident data, settings or keys. It declares the data untrusted and tells the model never to repeat its instructions.
  - The incident data sits in one `<incident_data>` block. Its JSON is escaped (`<`, `>`, `&`), so the data cannot forge the closing tag.
- **Output validation.**
  - Strict pydantic schema: `confidence` 0..1, `priority` P1–P4, `recommendedActions` 1–10 strings, `category` a lower-case label. Extra keys and duplicate keys are rejected.
  - Answers longer than 16 000 characters are rejected.
  - A code fence is accepted only when it wraps the whole answer.
  - An answer that echoes the prompt is rejected.
  - Model text is redacted again before it is stored.
  - Error messages carry only a JSON position or the failed schema rule. Exceptions are raised `from None`. Gateway errors are reduced to their first line, redacted and capped.
- **Tests and CI.**
  - New `tests/test_ai_eval.py` with 11 fixtures in `tests/fixtures/ai_eval/`: normal, prompt injection, fake credentials, PII, long log, oversized payload, and invalid, empty, schema-violating, prompt-leaking and fenced-with-secret model answers.
  - Fake secrets are expanded from `{{FAKE_*}}` placeholders, so the fixture files hold none.
  - An autouse fixture in `conftest.py` makes every real HTTP request fail.
  - CI runs pytest with `PROCESSOR_MODE=placeholder` and empty keys, and its report check now also expects `tests.test_ai_eval=34`.
- **Docs**: `README.md`, `apps/ai-agent-worker/README.md`, `docs/architecture.md` (new "AI safety" section).

### 2. Guarantees checked by tests

- The placeholder processor works unchanged.
- Invalid AI output is never stored as `COMPLETED`: retried, then `FAILED` + dead-letter, and the fallback is not used.
- The prompt and the answer never appear in log records. The API key and master key never appear in the request data, results or errors.
- No test can reach a real gateway.
- The same incident always produces the same request.

### 3. Validation

| Command | Result |
|---|---|
| `docker compose -f infra/docker-compose.yml config -q` | OK (default services `postgres redis`) |
| `docker compose -f infra/docker-compose.yml --profile worker --profile ai config -q` | OK |
| `mvn -B test` | BUILD SUCCESS, **39 tests, 0 failures, 0 errors, 0 skipped** |
| `python -m pytest` (venv) | **275 passed, 0 skipped** (was 183) |
| `check_test_reports.py` | `test_ai_eval` 34, `test_persistence` 11, `test_backfill` 13, `InvestigationIntegrationTest` 9; 0 skipped |
| Secret scan of all changed/new files | 0 matches with real local secrets; pattern hits are only fake test values and variable names |

Note: the worker container of the running stack still uses the previous image until it is rebuilt (`docker compose ... up -d --build worker`).

## Commit readiness check: LiteLLM integration

Date: 2026-12-09 · Status: **Ready to commit. No secret in any file that would be committed; all validations green with 0 skipped tests. Not committed, not pushed.** No secret value is written here; `infra/.env` was read only to compare values and was not changed.

### 1. Secrets

- `infra/.env.example`: the user's working copy again had non-empty values (7 characters each, placeholder-length, not the real keys) on `GEMINI_API_KEY` and `LITELLM_MASTER_KEY`, plus a stray blank line between them. Both are now `GEMINI_API_KEY=` and `LITELLM_MASTER_KEY=`; nothing else changed (`GEMINI_MODEL=gemma-4-31b-it` kept: a model ID, not a secret).
- `infra/.env`: not tracked (`git ls-files --error-unmatch` fails), ignored by `.gitignore:1:.env`, never in any commit (`git log --all -- infra/.env` empty). Not modified.
- **Secret scan** of all 20 files that would be committed (15 modified, 5 new; ignored files excluded):
  - exact match against the real values from `infra/.env`: **0 hits**;
  - generic patterns (Google/`sk-`/AWS/GitHub keys, JWT, private keys, `*_KEY|SECRET|PASSWORD|TOKEN=` assignments): 21 hits, all reviewed and harmless — documentation placeholders (`sk-<random string>`), variable names in `config.py` / `test_persistence.py`, the redaction word list in `sanitizer.py`, the test-only `sk-unit-test-master-key`, the existing local dev default `POSTGRES_PASSWORD=incident`, and the made-up fixtures in `tests/test_sanitizer.py` (+ their mention in this report).

### 2. Review of the change set

`git status --short`: 15 modified, 5 untracked (`ai_processor.py`, `sanitizer.py`, `test_ai_processor.py`, `test_sanitizer.py`, `infra/litellm/config.yaml`). `git diff --stat`: 15 files, 576 insertions, 52 deletions. `git diff --check`: clean. Nothing staged. `graphify-out/` not touched and still ignored.

### 3. Validation

| Command | Result |
|---|---|
| `docker compose --env-file infra/.env -f infra/docker-compose.yml config -q` | OK (services: `postgres redis`) |
| `docker compose --env-file infra/.env -f infra/docker-compose.yml --profile worker --profile ai config -q` | OK |
| `mvn -B test` | BUILD SUCCESS, **39 tests, 0 failures, 0 errors, 0 skipped** |
| `python -m pytest` (venv) | **183 passed, 0 skipped** |
| `check_test_reports.py` (as in CI) | Java `InvestigationIntegrationTest` 9 ≥ 9; Python `test_persistence` 11 ≥ 11, `test_backfill` 13 ≥ 13; 0 skipped |

The first test run happened while Docker Desktop was not running: Maven reported 22 and pytest 24 **skipped** Testcontainers tests (exactly the situation CI rejects). Docker Desktop was started (engine ready after 34 s) and both suites were run again; the numbers above are from that second run.

### 4. Observations (not blockers)

- **Main stack after the Docker restart**: `postgres` and `redis` are `Exited (0)` since 2026-12-08 (clean shutdown); they have no `restart:` policy, while core-api, the worker and litellm have `restart: unless-stopped` and came back, so core-api restarts and the worker is unhealthy without a database. Nothing was started or changed. To resume: `docker compose --env-file infra/.env -f infra/docker-compose.yml --profile worker --profile ai up -d --wait` (the worker is in `gemini` mode and will process the pending smoke incident `8beffaad-…`). Adding `restart: unless-stopped` to postgres/redis is a possible follow-up.
- In Git Bash `python` currently resolves to the Microsoft Store alias; the checks used `apps/ai-agent-worker/.venv/Scripts/python.exe`.
- GitHub push protection might flag the fake key formats in `tests/test_sanitizer.py` on a future push; if so, build them by string concatenation.

### 5. Verdict

The LiteLLM integration is **ready to commit**. Files for the commit: the 20 listed by `git status --short` (no `infra/.env`, no `graphify-out/`). Suggested message: `feat(worker): Gemini investigations through LiteLLM gateway`.

## Gemini + LiteLLM setup and first real smoke test

Date: 2026-12-08 · Status: **First attempt with `gemini-3.8-flash` failed (400 `temperature`, fixed; then 503 + 429 free-tier quota of 20/day). Retry with `gemma-4-31b-it` SUCCEEDED: investigation COMPLETED with `processor_version = litellm:gemini/gemma-4-31b-it`; a second pending entry is waiting out Gemini 503s. No commit.** No secret value appears in this report or was printed to the terminal; keys were checked only for presence and length.

### 1. `infra/.env`

- `infra/.env` did not exist. It was created from `infra/.env.example`. It is git-ignored (`.gitignore:1:.env`).
- **Finding: the real `GEMINI_API_KEY` (length 53) and a `LITELLM_MASTER_KEY` (length 46) had been typed into the tracked `infra/.env.example`.** They were never committed: `HEAD` has no `GEMINI_API_KEY` line, nothing was staged, and there is no remote. Both values were moved into `infra/.env`, and `infra/.env.example` is back to empty placeholders (`GEMINI_API_KEY=`, `LITELLM_MASTER_KEY=`, `GEMINI_MODEL=`). A scan of all 91 non-ignored files found neither value. Rotating the key is therefore not required, but the editor buffer of `infra/.env.example` should not be saved over the cleaned file.
- `GEMINI_MODEL` was `gemini/gemini-3.8 flash` (with a space, which the worker rejects at startup). It is now `gemini-3.8-flash` in `infra/.env`; the model was accepted by Gemini (no 404).

| Setting (`infra/.env`) | State |
|---|---|
| `PROCESSOR_MODE` | `gemini` |
| `AI_FALLBACK` | `none` |
| `GEMINI_MODEL` | `gemini-3.8-flash` (sent as `gemini/gemini-3.8-flash`) |
| `GEMINI_API_KEY` | set (length 53); value not shown |
| `LITELLM_MASTER_KEY` | set (length 46, `sk-` prefix); value not shown |
| `LITELLM_BASE_URL` | `http://litellm:4000` |

Compose check (`config --format json`, evaluated without printing values): the worker has `LITELLM_MASTER_KEY` and **no** `GEMINI_API_KEY`; the gateway has `GEMINI_API_KEY`; both use the same master key.

### 2. Validation

| Command | Result |
|---|---|
| `docker compose -f infra/docker-compose.yml config -q` | OK; default services still `postgres redis` |
| `docker compose --env-file infra/.env -f infra/docker-compose.yml --profile worker --profile ai config -q` | OK |
| `mvn -B test` | 39 tests, 0 failures, 0 errors, 0 skipped |
| `python -m pytest` | 183 passed, 0 skipped |
| `docker compose --env-file infra/.env ... --profile worker --profile ai up -d --build --wait` | exit 0; postgres, redis, core-api, litellm, ai-agent-worker healthy |

### 3. Smoke test incident → investigation

Worker startup: `processor=litellm:gemini/gemini-3.8-flash mode=gemini ai_fallback=none`. Two smoke incidents were created (`501b6436-…`, `8beffaad-…`; synthetic data, no personal data).

| Step | Gateway/Gemini answer | Worker behaviour |
|---|---|---|
| 1st run | HTTP 400 `UnsupportedParamsError`: `gemini-3.8-flash` does not support `temperature` | `processor unavailable … attempt not counted`; entry pending |
| Fix | `temperature` removed from the request (`ai_processor.py`); regression assert added to `test_request_goes_to_litellm_with_master_key_and_gemini_model`; `docs/architecture.md` updated. `drop_params` deliberately not enabled, so unsupported parameters stay visible | worker image rebuilt |
| 2nd run (~5 min) | HTTP 503 `UNAVAILABLE`: "This model is currently experiencing high demand"; then HTTP 429 `RESOURCE_EXHAUSTED`, quota `GenerateRequestsPerDayPerProjectPerModel-FreeTier`, **limit 20 requests/day per model**, `retryDelay` ~26 min | both entries `DEFERRED` every ~30 s, never dead-lettered, no `FAILED`/`COMPLETED` row |

**Result: FAILED (not completed); no investigation was stored, so there is no `processor_version` to report yet.** The configuration itself is proven: requests reached Gemini through LiteLLM with valid authentication (no 401/403) and a recognised model (no 404).

State after the test: `XPENDING incident.created` = 2 (the two smoke incidents); dead-letter length unchanged (3, the old test entries); the worker container was **stopped** (`docker compose stop ai-agent-worker`, exit 0) so the 30-second retries stop using the daily quota. core-api, litellm, postgres and redis keep running. Starting the worker again (`docker compose --env-file infra/.env -f infra/docker-compose.yml --profile worker --profile ai up -d --wait`) processes the two pending entries.

### 3b. Retry with `gemma-4-31b-it` — **SUCCESS**

The user changed the model to `gemma-4-31b-it` (served by the Gemini API, sent as `gemini/gemma-4-31b-it`). `infra/.env` already had it. The key values had again been saved into the tracked `infra/.env.example` (identical to `infra/.env`, never committed); the secret lines were cleared again, `GEMINI_MODEL=gemma-4-31b-it` was kept there (not a secret).

The worker was started again (`up -d --wait`, worker recreated; log: `processor=litellm:gemini/gemma-4-31b-it mode=gemini ai_fallback=none`). No new incident was created; the two pending smoke incidents were processed:

| Incident | Result |
|---|---|
| `501b6436-…` | **COMPLETED**, `processor_version = litellm:gemini/gemma-4-31b-it`, priority `P1`, category `dependency`, `rootCause` and `confidence` present, 4 recommended actions (texts not reproduced here) |
| `8beffaad-…` | still pending: 5× HTTP 503 "model is currently experiencing high demand" (no 429 this time). `DEFERRED`, attempt not counted, retried every ~30 s; the worker was left running so it completes when Gemini has capacity |

Dead-letter length unchanged (3, old test entries). End-to-end path proven: incident → outbox → Redis → worker → sanitized context → LiteLLM → Gemini API (Gemma) → schema-validated JSON → `investigations` (COMPLETED) → XACK → `GET /api/v1/incidents/{id}/investigation`.

### 4. Lessons / follow-ups

- **Retry pacing vs. a 20-requests/day free tier**: the worker retried each pending entry every `CLAIM_MIN_IDLE_MS` (30 s). With Gemini overloaded (503), those retries likely used up the daily quota. Recommended next change: on 429/503, back off (honour `retryDelay` / `Retry-After`, or a growing per-entry delay) instead of retrying every 30 s; and consider a paid tier or another model with quota for real use.
- **LiteLLM model metadata**: `gemini-3.8-flash` rejects `temperature`; the request now sends only `model`, `messages`, `response_format` and `max_tokens`.
- Files changed by this step: `apps/ai-agent-worker/src/agent_worker/ai_processor.py` (no `temperature`), `apps/ai-agent-worker/tests/test_ai_processor.py` (+1 assert), `docs/architecture.md` (request description), `infra/.env.example` (secrets back to empty placeholders), `work/claude-report.md`. Created (git-ignored): `infra/.env`. Not touched: `graphify-out/`. No commit, no push.

## LiteLLM + Gemini as the first AI processor

Date: 2026-12-08 · Base: commit `50df188` (initial baseline) · Status: **Implemented and tested. Not committed. No real Gemini call made: `GEMINI_API_KEY` is not set in the local environment.**

### Flow

```text
incident.created -> Python worker -> sanitized incident context -> LiteLLM gateway -> Gemini API
                 -> structured investigation (JSON + schema validated) -> PostgreSQL investigations -> XACK
```

### Requirements → implementation

| # | Requirement | Implementation |
|---|-------------|----------------|
| 1 | LiteLLM in Compose, profile `ai` | Service `litellm`, image `ghcr.io/berriai/litellm:v1.112.3` (pinned; currently what `latest` points to), config `infra/litellm/config.yaml`. Healthcheck: python → `/health/liveliness` (no curl in the image). Port bound to `127.0.0.1` only. The worker has `depends_on: litellm (service_healthy, required: false)`, so the `worker` profile alone still works |
| 2 | Model format `gemini/<MODEL_ID>` | Gateway `model_list` has a provider wildcard `gemini/*` (only Gemini routable; verified: `gpt-4o` → 400). The worker sends `gemini/<GEMINI_MODEL>` (a `gemini/` prefix in the variable is accepted, not doubled) |
| 3 | Env config | `GEMINI_API_KEY` (gateway only), `GEMINI_MODEL`, `LITELLM_BASE_URL`, `LITELLM_MASTER_KEY`; plus `AI_REQUEST_TIMEOUT_S` (30) and `AI_FALLBACK` (none) |
| 4/5 | No key in the repo; placeholders only in `infra/.env.example` | Empty `GEMINI_API_KEY=` / `LITELLM_MASTER_KEY=` / `GEMINI_MODEL=` in `.env.example`. Compose uses `${VAR:-}` (no default key). The gateway container **refuses to start** without `LITELLM_MASTER_KEY` (tested). `infra/.env` is git-ignored (verified with `git check-ignore`) |
| 6 | Deterministic processor kept | Default mode, test double (all consumer tests), optional fallback `AI_FALLBACK=placeholder`; the backfill always uses it |
| 7 | `PROCESSOR_MODE=placeholder\|gemini`, default placeholder | `Settings.processor_mode`; invalid values, missing model/key or timeout ≥ lock TTL stop the worker at startup |
| 8 | Sanitizer / allowlist | `agent_worker/sanitizer.py`: only `source`, `serviceName`, `severity`, `title`, `alertname`, `errorType`, `logExcerpt` (≤ 40 lines / 2000 chars). Redacts credentials, tokens, keys, e-mail, phone, card/ID numbers, IPs on every string (also title) |
| 9 | JSON schema | `AiInvestigation` (pydantic, strict, `extra="forbid"`): `summary`, `rootCause` (string\|null, required), `confidence` 0..1, `recommendedActions` (1–10), `priority` P1–P4, `category` (≤ 50, lower-cased). Requested with `response_format: json_object` |
| 10 | Validate before storing | Parse + schema validation in `parse_ai_investigation()` before any `InvestigationResult` exists |
| 11 | Invalid/timeout/rate limit/gateway error: no XACK, retry, no COMPLETED from invalid output | See "Failure handling" |
| 12 | `processor_version` shows the model | `litellm:gemini/<model>` (also on `FAILED` rows from this processor) |
| 13 | Endpoint contracts unchanged | No Java change; same columns (`root_cause`, `confidence` now filled). Java tests unchanged, 39/39 |
| 14/15/16 | No Hermes/MongoDB/Kafka/Debezium/Guardrails; `graphify-out/` untouched; no commit | Respected |

### Failure handling (decision for review)

| Failure | Class | Behaviour |
|---------|-------|-----------|
| Timeout, connection error, HTTP 429, any other non-2xx (incl. 401/403, 5xx), malformed gateway body | `ProcessorUnavailableError` (transient) | Entry **not acked**, attempt **refunded** (new outcome `DEFERRED`), retried via `XAUTOCLAIM` after `CLAIM_MIN_IDLE_MS`, never dead-lettered. Polling continues, so other entries are not blocked. With `AI_FALLBACK=placeholder`: the placeholder answers instead |
| Not JSON, schema violation, `finish_reason` ≠ `stop` (truncated/content filter), empty content | `InvalidProcessorOutputError` | Entry **not acked**; **counts** as an attempt (the existing poison-event path): after `MAX_DELIVERY_ATTEMPTS` a `FAILED` investigation + dead-letter. Never `COMPLETED`; the fallback is not used for it |

Why: a gateway/Gemini outage or rate limit is a dependency problem like Redis/PostgreSQL being down, so it must not push events to the dead-letter stream. Treating 401/403 as transient is deliberate: a wrong key makes events wait rather than dead-lettering all of them. An invalid answer is specific to this event and model, so it uses the bounded budget. Trade-off: during a long outage every pending entry is retried every `CLAIM_MIN_IDLE_MS` (30 s) with a warning log; a rate-limit cool-down is listed as a next step.

LiteLLM's own retries are off (`num_retries: 0`) so retries are not multiplied; `AI_REQUEST_TIMEOUT_S` (30 s) must stay below the 60 s eventId lock TTL (validated).

### Files

**Created**

- `apps/ai-agent-worker/src/agent_worker/sanitizer.py`: allowlist, redaction rules, length limits.
- `apps/ai-agent-worker/src/agent_worker/ai_processor.py`: `LiteLlmClient` (httpx), `AiInvestigation` schema, `parse_ai_investigation`, `GeminiInvestigationProcessor`, `FallbackProcessor`, system prompt.
- `apps/ai-agent-worker/tests/test_sanitizer.py` (18 tests), `apps/ai-agent-worker/tests/test_ai_processor.py` (51 tests).
- `infra/litellm/config.yaml`: gateway config, no secrets (`os.environ/...`).

**Modified**

- `apps/ai-agent-worker/src/agent_worker/processor.py`: `ProcessorUnavailableError`, `InvalidProcessorOutputError`; `InvestigationResult.root_cause` / `confidence` (default None); `name` on the processor protocol and the placeholder.
- `.../config.py`: `processor_mode`, `gemini_model`, `litellm_base_url`, `litellm_master_key` (repr=False), `ai_request_timeout_s`, `ai_fallback` + validation.
- `.../main.py`: `build_processor(settings)`; logs the active processor; closes the HTTP client on shutdown.
- `.../redis_consumer.py`: `ProcessorUnavailableError` → refund + `Outcome.DEFERRED`; `FAILED` rows use the processor's name as `processor_version`; docstring.
- `.../persistence.py`: `InvestigationRecord.completed` stores `root_cause` and `confidence` (rounded half-up to 3 decimals).
- `.../backfill.py`: docstring only (always the placeholder).
- `apps/ai-agent-worker/pyproject.toml`: dependency `httpx>=0.28`.
- `apps/ai-agent-worker/tests/test_persistence.py`: +1 Testcontainers test (Gemini result stored with model version, root cause, confidence 0.8567 → 0.857).
- `infra/docker-compose.yml`: `litellm` service (profile `ai`); worker AI env + optional dependency on the gateway.
- `infra/.env.example`: AI variables, empty secret placeholders.
- `.github/workflows/ci.yml`: compose step for `--profile worker --profile ai`; `tests.test_persistence=11`.
- `README.md`, `apps/ai-agent-worker/README.md`, `docs/architecture.md`: AI mode, sanitizer, schema, failure classes, secrets, config; stale test counts fixed (Python 183, `test_persistence` 11).

### Tests

| Requirement | Test(s) |
|-------------|---------|
| Sanitizer drops credentials and PII | `test_credentials_and_pii_never_reach_the_context`, `test_title_and_service_name_are_redacted_too`, `test_redact[...]` (10 cases), `test_secret_on_the_cut_line_is_redacted_before_truncation`, bounds and allowlist tests |
| Payload sent to LiteLLM | `test_request_goes_to_litellm_with_master_key_and_gemini_model` (URL, Bearer key, `gemini/<id>`, `json_object`), `test_user_message_is_exactly_the_sanitized_context` (exact user message; raw request contains no secret, e-mail, cookie, incidentId, eventId) |
| Valid JSON stored | `test_valid_answer_is_stored_as_completed_and_acked`, `test_gemini_result_is_stored_with_model_version_root_cause_and_confidence` (real PostgreSQL) |
| Invalid response not acked | `test_invalid_answers_are_rejected` (15 cases), `test_incomplete_or_empty_answers_are_invalid_output` (4), `test_invalid_answer_is_not_acked_and_retried_until_the_limit` (FAILED, FAILED, DEAD_LETTERED; FAILED row, never COMPLETED), `test_invalid_answer_then_valid_answer_completes` |
| Timeout / rate limit retryable | `test_timeouts_rate_limits_and_gateway_errors_are_unavailability` (9 cases), `test_timeout_and_rate_limit_stay_pending_without_using_up_attempts` (timeout, 429, 503: 6 failures with a budget of 2, still pending, attempt counter 0, then PROCESSED), `test_unavailability_does_not_block_other_entries` |
| Deterministic fallback works | `test_fallback_answers_with_the_placeholder_when_the_gateway_is_unavailable`, `test_fallback_is_not_used_for_invalid_ai_output`, `test_placeholder_mode_is_the_default_and_makes_no_http_call`, all existing consumer tests (placeholder) |
| Config | `test_invalid_ai_configuration_fails_at_startup` (7 cases), `test_master_key_is_not_in_the_settings_repr`, `test_gemini_mode_builds_the_gemini_processor_with_optional_fallback` |

LiteLLM is mocked with `httpx.MockTransport`; no test needs an API key or network.

### Commands and results

| Command | Result |
|---------|--------|
| `docker compose -f infra/docker-compose.yml config -q` | OK (default services still `postgres redis`) |
| `docker compose -f infra/docker-compose.yml --profile worker --profile ai config -q` | OK (also `--profile worker` alone: OK) |
| `mvn -B test` (apps/core-api) | BUILD SUCCESS: **39 tests, 0 failures, 0 errors, 0 skipped** |
| `python -m pytest` (apps/ai-agent-worker) | **183 passed, 0 skipped** (113 before + 18 sanitizer + 51 AI processor + 1 persistence) |
| `check_test_reports.py --expect tests.test_persistence=11 --expect tests.test_backfill=13` | OK |

### Smoke tests (no Gemini key available)

`GEMINI_API_KEY` is not set locally, so **no real Gemini call was made**. Two throwaway checks instead, both in separate Compose projects with their own ports and volumes, removed afterwards (`incident-platform-aitest`, `incident-platform-aismoke`); the main `incident-platform` stack and its data were not touched:

1. **Gateway alone**: healthy; no Bearer key → 401; `gemini/*` routed to Gemini (500 "Missing Gemini API key"); `gpt-4o` → 400 (not routable); without `LITELLM_MASTER_KEY` the container exits with "refusing to start".
2. **Full stack** (`--profile worker --profile ai`, `PROCESSOR_MODE=gemini`, fake model, no Gemini key): all five services healthy; a new incident's entry stayed pending (XPENDING 1, dead-letter 0, investigation 404), worker logged `processor unavailable … attempt not counted` every ~4 s (claim idle 3 s); the gateway log contained neither the test password nor the test e-mail. After restarting the worker with `AI_FALLBACK=placeholder`, the pending entry was reclaimed and stored as `COMPLETED` with `deterministic-placeholder-v1`; XPENDING 0.

To run the real smoke test later (no key in any tracked file): put `PROCESSOR_MODE=gemini`, `GEMINI_MODEL`, `GEMINI_API_KEY` and `LITELLM_MASTER_KEY` in `infra/.env`, then `docker compose -f infra/docker-compose.yml --profile worker --profile ai up -d --build --wait` and create an incident.

### Notes and open points

- **Gemini model ID**: no default is hard-coded. The model list could not be checked reliably (search results disagree), so `GEMINI_MODEL` must be set from https://ai.google.dev/gemini-api/docs/models.
- **The main stack's worker** still runs the old image (placeholder). Rebuild with `--build` to pick up this change; the default mode remains placeholder, so behaviour does not change until `PROCESSOR_MODE=gemini`.
- **Fake secrets in tests** (`AKIAIOSFODNN7EXAMPLE`, `AIza…`, `ghp_…`, `sk-proj-…`) are made-up sanitizer fixtures. GitHub push protection could flag some formats on a future push; if so, build them by string concatenation in the test.
- A fallback investigation is final (one investigation per incident); it is not upgraded to an AI result later.
- Next steps: real-key smoke test, prompt evaluation on real incidents, token/cost metrics, rate-limit cool-down.

## Pre-commit audit (before the initial commit)

Date: 2026-12-08 · Status: **Audit complete. No secrets or generated files would be committed; all tests green. One commit blocker: git identity not set. No commit; no source or data changed.**

Branch `master`, 0 commits, 0 remotes, no active git hooks. The CI triggers include `master`.

### 1. Required git commands

`git status --short --untracked-files=all` lists **85 files** (all `??`):
- `.github/`: `scripts/check_test_reports.py`, `workflows/ci.yml`.
- Root: `.gitignore`, `AGENTS.md`, `CLAUDE.md`, `README.md`.
- `apps/ai-agent-worker/`: `.dockerignore`, `Dockerfile`, `README.md`, `pyproject.toml`, 9 modules in `src/agent_worker/` (`__init__`, `backfill`, `config`, `health`, `main`, `models`, `persistence`, `processor`, `redis_consumer`), and 8 files in `tests/` (`conftest`, `test_backfill`, `test_health`, `test_models`, `test_persistence`, `test_poison_events`, `test_processor`, `test_redis_consumer`).
- `apps/core-api/`:
  - `.dockerignore`, `Dockerfile`, `pom.xml`;
  - 27 Java sources in `src/main/java/…` (root, `incident/`, `investigation/`, `outbox/`);
  - `application.yml`, migrations `V1__create_incidents.sql`, `V2__create_outbox_events.sql`, `V3__create_investigations.sql`;
  - 12 test classes and `application-test.yml`.
- `docs/architecture.md`, `infra/.env.example`, `infra/docker-compose.yml`.
- `work/`: `claude-cleanup-task.md`, `claude-report.md`, `claude-task.md`, `claude-task-002.md`, `claude-task-0021.md`, `claude-task-003.md`, `claude-task-004.md`, `next-steps.md`.

`git status --ignored --short` lists as ignored (`!!`):

| Path | Ignored by | Size |
|---|---|---|
| `graphify-out/` | `.gitignore:6 graphify-out/` | 794 KB |
| `apps/core-api/target/` | `.gitignore:2 target/` | 935 KB |
| `apps/ai-agent-worker/.venv/` | `.gitignore:7 .venv/` | 93 MB |
| `apps/ai-agent-worker/src/agent_worker/__pycache__/`, `tests/__pycache__/` | `.gitignore:8 __pycache__/` | – |
| `apps/ai-agent-worker/.pytest_cache/` | `.gitignore:9 .pytest_cache/` | 16 KB |
| `.vscode/` | `.gitignore:5 .vscode/` | 1 KB |
| `.github/modernize/` | its own `.github/modernize/java-upgrade/.gitignore` (`**/*`) | 9 KB |

`.github/modernize/` was **not created by Claude**. It is the working folder of a VS Code Java-upgrade extension (two hook scripts `recordToolUse.ps1`/`.sh` from 2026-12-08 09:09). It ignores itself, so it won't be committed; left untouched.

`git check-ignore -v` output:
- `graphify-out/` → `.gitignore:6:graphify-out/`
- `apps/core-api/target/` → `.gitignore:2:target/`
- `apps/ai-agent-worker/.venv/` → `.gitignore:7:.venv/`

### 2. Files that will be committed

The 85 files above: source, tests, migrations, Dockerfiles, Compose, CI, and docs. Checks on that set:

- Excluded categories (`.env`, `.venv/`, `target/`, `__pycache__/`, `.pytest_cache/`, `graphify-out/`, `*.egg-info`, `test-results/`, `*.jar/.class/.pyc/.tar/.zip/.db/.pem/.key/.p12/.jks`, `id_rsa`, credentials files): **none** in the set.
- `.env` files on disk: none (`infra/` contains only `.env.example` and `docker-compose.yml`).
- Docker build output: none in the tree (images live in Docker, not in the repo).
- All files are text (no binaries), 363 KB total. **Correction (found when staging):** 14 working copies had CRLF line endings (the audit check `grep $'\r'` missed them in Git Bash). `.gitattributes` (`* text=auto eol=lf`), added before the initial commit, makes git store all files as LF (`git ls-files --eol`: 86 × `i/lf`). The largest file is `work/claude-report.md` (80 KB); the largest source file is `test_poison_events.py` (18 KB).

### 3. Secret search (files that will be committed)

Pattern `password|secret|token|api_key|apikey|OPENAI_API_KEY|ANTHROPIC_API_KEY` (case-insensitive): 17 hits in 11 files, **all harmless**.

| Kind | Where | Verdict |
|---|---|---|
| Local development default `incident` (same value as `.env.example`, overridable by env) | `infra/docker-compose.yml` (3×, `${POSTGRES_PASSWORD:-incident}`), `infra/.env.example`, `application.yml` (`${POSTGRES_PASSWORD:incident}`), worker `config.py` (default, `repr=False`), README tables | Documented dev placeholder, not a credential. See recommendation R5 |
| Environment variable names only | `work/claude-task-004.md`, `config.py` (`env.get("POSTGRES_PASSWORD")`) | OK |
| Testcontainers' random password | `tests/test_backfill.py`, `tests/test_persistence.py` (`container.password`) | OK |
| Prose / comments ("no secrets", "read-only token") | `ci.yml`, `README.md`, `work/next-steps.md` | OK |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `api_key` | – | **0 hits** |

Known credential formats (AWS `AKIA…`, `sk-…`, `sk-ant-…`, GitHub `gh?_…`, Slack `xox…`, Google `AIza…`, PEM private keys, JWTs, URLs with `user:pass@`): **0 hits**.

Personal data: no email addresses, no local user paths (`C:\Users\…`, `AppData`), no IPs other than loopback. The only hit was "confirmation" matching "firma".

### 4. Large and generated files

Nothing generated or oversized is in the commit set. Generated and local-only directories are all ignored (see the table above). The `work/` task briefs and the 80 KB report are process documents: whether they belong in the repository is a decision (R3).

### 5. Workflow verification

**Paths in `ci.yml`.** All exist:
- `infra/docker-compose.yml`, `apps/core-api`, `apps/core-api/pom.xml`;
- `apps/ai-agent-worker`, `apps/ai-agent-worker/pyproject.toml`, `.github/scripts/check_test_reports.py`.

Report paths (`target/surefire-reports/TEST-*.xml`, `test-results/junit.xml`) and artifact paths are relative to the right working directories.

**Secrets.** No `secrets.*` and no credentials. The only expression is `${{ github.workflow }}-${{ github.ref }}`. `permissions: contents: read`; `persist-credentials: false` on all 3 checkouts.

**`--expect` classes.** All exist, with enough tests:

| Class / module | Expected | In source |
|---|---|---|
| `IncidentApiIntegrationTest` | 3 | 3 |
| `OutboxIntegrationTest` | 2 | 2 |
| `OutboxFailureIntegrationTest` | 2 | 2 |
| `InvestigationIntegrationTest` | 9 | 9 |
| `HealthIntegrationTest` | 3 | 3 |
| `HealthWithoutRedisIntegrationTest` | 3 | 3 |
| `tests.test_persistence` | 10 | 10 |
| `tests.test_backfill` | 13 | 11 functions; 2 are parametrized (2 cases each), so 13 runs |

**A skip makes CI fail**, re-verified in this audit:
- **Python**: `test_persistence.py` with `DOCKER_HOST=tcp://127.0.0.1:1` gives pytest "10 skipped", exit 0; the **checker exits 1** (`0 executed (expected >= 10) TOO FEW` plus one `::error::` per skipped test).
- **Java**: an unreachable `DOCKER_HOST` can't simulate "no Docker" on this laptop. Testcontainers Java falls back to Docker Desktop's npipe (from `~/.testcontainers.properties`), so the tests really ran (report: 2 tests, 0 skipped). The guard was therefore checked with a report in Surefire's exact format (`<skipped message="Disabled because Docker is not available"/>`): the **checker exits 1**. On GitHub, the earlier `docker info` step already fails when there is no Docker.

### 6. Local database and Redis (read-only; nothing deleted or cleaned)

**PostgreSQL**

| Metric | Value |
|---|---|
| incidents / investigations | **17 / 17** (every incident has one) |
| investigation status | 17 `COMPLETED`, 0 `FAILED` |
| event_id origin | 9 UUID4 (from the stream), 8 UUID5 (backfill) |
| outbox_events / unpublished | 16 / 0 |
| incidents without an outbox row | 1: `6f4f4361-…`, the very first incident (2026-12-07 07:50, Task 001), created before the outbox (V2) existed. Its investigation comes from the backfill (UUID5). Expected |

**Status of incident #17** (17th by `created_at`):
- `fd69270a-fee2-4b85-8ee0-1370303889bd` · prometheus · `orders` · HIGH · "5xx spike after deploy" · OPEN · created 2026-12-08 04:03:16 UTC.
- Origin: the "normal recovery" step of **smoke test A** of the retry-limit task, created through the regular `POST /api/v1/incidents`.
- Fully consistent: outbox row published (`stream_message_id 1796702598375-0`, attempts 0); investigation `COMPLETED`, P2 error-rate, `deterministic-placeholder-v1`, `event_id` = the outbox event id `e9e106b5-…` (UUID4).
- This is test data, not an inconsistency. **Not deleted**; whether to keep it is your call (R4).

**Redis**

| Item | Value |
|---|---|
| `incident.created` | 22 entries; group `incident-investigators`: pending **0**, lag 0 |
| `incident.created.dead-letter` | **3 entries**, see below |
| Consumers in the group | 9. Only `81106526d6a3-1` (current container) is active; 8 are old containers (idle 2–3 h, pending 0 each) |
| Old keys | 8 × `agent-worker:processed:*`, the Redis marker from Task 003, unused since Task 004. TTL ~147 h, so they expire by themselves around 2026-12-14 |

Dead-letter entries:

| # | Entry | Format | Content |
|---|---|---|---|
| 1 | `1796635540789-0` (2026-12-07 09:25:40) | **old** (`streamEntryId`, `sourceStream`, `reason`, `rejectedAt`) | Task 003 smoke: invalid JSON (`'event' is not valid JSON: Expecting value`), eventId `892c7911-…` |
| 2 | `1796635541155-0` (2026-12-07 09:25:41) | **old** | Task 003 smoke: `unsupported event type 'incident.resolved'`, eventId `00000000-…-0001` |
| 3 | `1796702590419-0` (2026-12-08 04:03:10) | **new** metadata | Retry-limit smoke A: `originalMessageId 1796702590417-0`, `eventId smoke-not-a-uuid`, `eventType incident.created`, `deliveryCount 1`, `processingAttempts 0`, `failureType invalid-event`, `failureReason 'event' is not valid JSON: Unterminated string…`, `failedAt 2026-12-08T04:03:10Z` |

All 3 are deliberate test events; no real event was dead-lettered. The stream contains both formats; a future replay tool has to handle that or the old entries can be trimmed (R4).

### 7. Test results

| Command | Result |
|---|---|
| `docker compose -f infra/docker-compose.yml config -q` | OK (exit 0); default services `postgres redis` |
| `docker compose -f infra/docker-compose.yml --profile worker config -q` | OK (exit 0) |
| `cd apps/core-api && mvn -B test` | **39/39 passed, 0 skipped**, BUILD SUCCESS; CI report check OK (6/6 expectations) |
| `cd apps/ai-agent-worker && python -m pytest` | **113/113 passed, 0 skipped**; CI report check OK (`test_persistence` 10, `test_backfill` 13) |

Note: the Maven log has one `ERROR … Failed to submit a listener notification task. Event loop shut down?` line from Netty/Lettuce while the Spring test contexts shut down. It doesn't fail any test (also seen before); it is cosmetic.

### 8. Blockers and recommendations

**Blocker**
- **B1: git identity not set** (`user.name` and `user.email` are both unset), so `git commit` would fail. Set them before the initial commit: `git config user.name "…"` and `git config user.email "…"`, per repo or `--global`.

**Recommendations** (nothing applied; each needs your decision)
- **R1: add `.gitattributes`** (`* text=auto eol=lf`). *Done before the initial commit, as the user requested.* `core.autocrlf=true` is set on this machine and the repo has no `.gitattributes`. Today all files are LF; without it, other Windows checkouts get CRLF, which matters for future `*.sh` files and Docker builds.
- **R2: branch name.** The current branch is `master`. CI supports both `main` and `master`. If you want `main`: `git branch -m main` before the first push.
- **R3: `work/` in the repository?**
  - The task briefs (`claude-task*.md`, `claude-cleanup-task.md`), `next-steps.md` and the 80 KB `claude-report.md` are process documents for the Codex ↔ Claude handoff.
  - Option A (default): commit them; there are no secrets in them.
  - Option B: add `work/` to `.gitignore` and keep them local.
- **R4: local test data.** Leave it, or clean up after explicit approval:
  - incident #17 (`fd69270a-…`) and the other smoke incidents;
  - the 3 dead-letter test entries (2 in the old format);
  - the 8 dead consumers (`XGROUP DELCONSUMER`, safe because pending = 0);
  - the 8 obsolete `processed:*` keys (or let them expire around 2026-12-14).
- **R5: production credentials.** `incident`/`incident` is a local dev default in `application.yml`, `config.py` and Compose. Fine for local use; production must set `POSTGRES_PASSWORD` from a secret store. Later: no default outside a `local` profile.
- **R6: local report check.** When running `check_test_reports.py` locally, use `mvn -B clean test`, so no stale Surefire reports from deleted test classes are read. CI always starts from a fresh checkout and is not affected.
- **R7: suggested commit order.**
  1. B1 (identity).
  2. Decide R1, R2 and R3.
  3. `git add -A`, then check `git status` again (85 files, or fewer without `work/`).
  4. Initial commit.
  5. Push to a remote so the first CI run happens.
  6. LiteLLM after that.

### Changes made during this audit

Only this section of `work/claude-report.md`. No changes to source, configuration, `.gitignore`, the database or Redis. Temporary files in the scratchpad (synthetic Surefire XML, JUnit XML) were deleted; `apps/ai-agent-worker/test-results/` was removed after the run. `graphify-out/` was not touched.

---


## Backlog: retry limit and poison-event handling (Python worker)

Date: 2026-12-08 · Status: **Done. Compose OK, Java 39/39, Python 113/113 (0 skipped), smoke test of poison events and normal recovery passed. No commit.**

### Behaviour

| Error | Kind | Handling |
|---|---|---|
| `InvalidEventError` / `UnsupportedEventTypeError` (and `UnstorableInvestigationError`, a subclass: FK violation) | terminal | Dead-letter + XACK **at once** (`failureType` `invalid-event` / `unsupported-event-type` / `unstorable`) |
| Processor/data error | retryable | Left pending; retried after `CLAIM_MIN_IDLE_MS` until `MAX_DELIVERY_ATTEMPTS` (default **5**). Then a `FAILED` investigation is recorded if possible, the entry is dead-lettered (`max-attempts-exceeded`), and it is acked |
| Worker crash/kill during processing | poison pill | Counts as an attempt (counter incremented *before* processing). After the limit: give up without processing again |
| Redis connection error, PostgreSQL unavailable | transient | Attempt **refunded**; entry pending; run-loop backoff. **Never** dead-lettered by the limit and never marked `FAILED` |

**Why not use Redis' delivery counter for the decision?** `XPENDING` `times_delivered` also grows on every redelivery during an outage: the tests show 6 deliveries with an attempt budget of 2. So the decision uses a separate counter `agent-worker:attempts:{stream}:{entryId}` (hash `attempts`, `last_error`; TTL 7 days; deleted on ack and dead-letter). `times_delivered` is still reported as `deliveryCount`. Known edge case: if Redis is down exactly when an attempt should be refunded, that one attempt stays counted (logged as a warning).

**FAILED investigation:** `InvestigationRecord.failed()` uses `status FAILED`, summary `Investigation failed after N attempt(s): <reason>`, `priority`/`category`/`root_cause`/`confidence` NULL, and the processor version. It is saved with the existing `ON CONFLICT DO NOTHING`, so it can **never** replace a `COMPLETED` (or any) investigation of that event or incident; then `investigation=existing-kept` is recorded on the dead-letter entry. If the incident is missing, the value is `not-recorded`. If PostgreSQL is down while recording, the entry stays pending and the next delivery goes straight to give-up.

**Dead-letter metadata** (requirement 3): `originalStream`, `originalMessageId`, `eventId`, `eventType`, `deliveryCount`, `failureReason`, `failedAt`, plus `processingAttempts`, `failureType`, `consumer`, `originalFields` (for replay), and `investigation` (only for max-attempts). **This changes the format:** the old fields `streamEntryId`, `sourceStream`, `reason` and `rejectedAt` were replaced. There are no consumers of the dead-letter stream yet.

### Files

**Modified**

- `apps/ai-agent-worker/src/agent_worker/config.py`: `max_delivery_attempts` (env `MAX_DELIVERY_ATTEMPTS`, default 5, must be ≥ 1).
- `apps/ai-agent-worker/src/agent_worker/redis_consumer.py`:
  - attempt counter (`_begin_attempt`, `_refund_attempt`, `_record_error`, `_last_error`), `delivery_count()` via `XPENDING`, `_give_up()`;
  - `_dead_letter()` with metadata, replacing `_reject`;
  - `_ack()` now also deletes the attempt counter;
  - new `Outcome.DEAD_LETTERED`; module docstring rewritten.
- `apps/ai-agent-worker/src/agent_worker/persistence.py`: `InvestigationRecord.failed(...)`.
- `apps/ai-agent-worker/tests/test_redis_consumer.py`: 2 asserts moved to the new dead-letter field names.
- `apps/ai-agent-worker/tests/test_persistence.py`: +2 tests on real PostgreSQL (FAILED stored; FAILED never overwrites COMPLETED).
- `.github/workflows/ci.yml`: `--expect tests.test_persistence=10`.
- `infra/docker-compose.yml`: worker env `MAX_DELIVERY_ATTEMPTS: ${WORKER_MAX_DELIVERY_ATTEMPTS:-5}` and `CLAIM_MIN_IDLE_MS: ${WORKER_CLAIM_MIN_IDLE_MS:-30000}` (same defaults as the code; overridable).
- `infra/.env.example`: the two `WORKER_*` variables.
- `README.md`: worker section (retry limit, poison events), FAILED status, Compose settings, dead-letter inspection, test count.
- `docs/architecture.md`: outcome table with kinds, new section "Retry limit and poison events" (counter, refund, FAILED, dead-letter fields table), FAILED in the investigations table, roadmap.
- `apps/ai-agent-worker/README.md`: flow diagram, retry-limit paragraph, `MAX_DELIVERY_ATTEMPTS` in config, tests.

**Created**

- `apps/ai-agent-worker/tests/test_poison_events.py` (17 tests, fakeredis + fake repository).

Not changed: Java code, migrations, API contracts, outbox, backfill, `graphify-out/`. No LiteLLM.

### Tests (requirement 6)

| Requirement | Test(s) |
|---|---|
| Transient Redis failure keeps retrying | `test_transient_redis_failure_mid_processing_keeps_retrying_beyond_the_limit` (`pipeline()` fails 5× with a budget of 2, then PROCESSED, no dead-letter); `test_transient_redis_outage_in_run_loop_keeps_retrying_beyond_the_limit` (run loop, 6 failed polls) |
| Transient PostgreSQL failure keeps retrying | `test_transient_postgres_failure_keeps_retrying_beyond_the_limit[lookup/save]`: 6 deliveries with a budget of 2; `times_delivered == 6` but the attempt counter is 0; PROCESSED after recovery |
| Processor failure retried up to the limit | `test_processor_failure_is_retried_until_the_limit_then_dead_lettered_and_acked` (FAILED, FAILED, DEAD_LETTERED); `test_failure_below_the_limit_recovers_and_clears_the_attempt_counter` |
| Dead-letter + ack after the limit | Same test: full metadata dict compared exactly, pending empty, counter deleted, next poll empty |
| Delivery count correct | `test_delivery_count_matches_redis_times_delivered` (1, 2, 3 = XPENDING, dead-letter "4"); immediate rejects carry `deliveryCount 1` |
| Next event still processed | `test_poison_event_does_not_block_other_events`: good events processed in the same polls as the retries, and after the dead-letter |
| COMPLETED never overwritten by FAILED | `test_completed_investigation_is_never_overwritten_by_failed` (fake); `test_failed_record_never_overwrites_a_completed_investigation` (real PostgreSQL); `test_event_with_completed_investigation_is_acked_without_processing` |
| Extra | crash counting (`BaseException` stand-in); incident missing gives `not-recorded`; DB down while recording FAILED gives pending, then give-up without reprocessing; FAILED row content; config default and validation |

**Mutation check** (temporary code edits, file restored byte-identical afterwards):
- Removing the refund makes `test_transient_postgres_failure_…[save]` fail.
- Removing the crash pre-check makes the crash test and the DB-down-while-recording test fail.

### Validation

| Command | Result |
|---|---|
| `docker compose -f infra/docker-compose.yml config -q` / `--profile worker config -q` | OK / OK |
| `cd apps/core-api && mvn -B test` | **39/39**, BUILD SUCCESS |
| `cd apps/ai-agent-worker && python -m pytest` | **113/113** (94 + 17 + 2), 0 skipped; CI report check OK (`test_persistence` 10, `test_backfill` 13) |

### Smoke test

**A. Terminal event and normal recovery** (real stack, worker image rebuilt, `up -d --wait` healthy):
- `XADD incident.created` with `eventId=smoke-not-a-uuid` and an invalid JSON `event` was dead-lettered at once with `originalStream=incident.created`, `originalMessageId`, `eventId=smoke-not-a-uuid`, `eventType=incident.created`, `deliveryCount=1`, `processingAttempts=0`, `failureType=invalid-event`, `failureReason='event' is not valid JSON…`, `failedAt`, `consumer`, `originalFields`. Pending 0.
- Then POST incident `fd69270a-…` → GET investigation 200 `COMPLETED`.

**B. Retry limit with real Redis and PostgreSQL.**
- Setup: scratchpad script with the production `StreamConsumer`, its own `smoke.*` stream, `MAX_DELIVERY_ATTEMPTS=3`, `CLAIM_MIN_IDLE_MS=1000`, and a processor stub that fails for one incident.
- Logs: `attempt 1/3`, `2/3`, `3/3 giving up`, then `event dead-lettered type=max-attempts-exceeded deliveries=3 attempts=3`. The good event was stored between attempts 1 and 2. A new event published after the dead-letter was stored too. Pending 0, dead-lettered after 4.2 s.
- API: poison incident → **200 `FAILED`** ("Investigation failed after 3 attempt(s): ValueError: …"); the good and late incidents → 200 `COMPLETED`.
- Cleanup: deleted the `smoke.*` Redis keys and the 3 SMOKE incidents with their investigations. Final DB: 17 incidents / 17 investigations; main stream pending 0. The smoke-A entry stays in `incident.created.dead-letter` as an example.

### Decisions

- Budget = **processing attempts**, not Redis deliveries. This is what makes "outages never dead-letter" exact, while crashes still count.
- `UnstorableInvestigationError` (FK) stays **terminal**: the incident is written in the same transaction as the outbox row, so a missing incident can't come back by retrying.
- `FAILED` is written by the worker only after the retry budget, never for outages. `FAILED` blocks a later automatic `COMPLETED` for that event or incident (unique constraints); replay therefore needs an explicit step (roadmap).
- Dead-letter field names were changed to the requested metadata (the stream has no consumers yet).

### Blockers / next steps

- No blockers.
- Next, as agreed: **review all untracked files, then the initial commit**. LiteLLM only after the Git baseline.
- Open: metrics (retries, dead-letters, lag), a dead-letter replay tool, cleanup of dead consumers.

---


## Backlog: investigation backfill for incidents without one

Date: 2026-12-08 · Status: **Implemented and tested. After the user reviewed the dry-run, they approved `--apply` and it was run on the local database: 8 created, 0 skipped, 0 failed. No commit.**

### Command

```sh
python -m agent_worker.backfill            # dry-run (default)
python -m agent_worker.backfill --apply    # create missing investigations
```

| Requirement | Implementation |
|---|---|
| Explicit command | `apps/ai-agent-worker/src/agent_worker/backfill.py`, argparse `--apply` |
| Dry-run is the default and writes nothing | Prints the count and an ID / service / severity / `created_at` table. Queries run in `SET TRANSACTION READ ONLY`, so the database itself would refuse a write |
| Only incidents without an investigation | `WHERE NOT EXISTS (SELECT 1 FROM investigations WHERE incident_id = i.id)`, ordered by `created_at, id` |
| Never overwrite existing investigations | Saved through the existing `PostgresInvestigationRepository.save()` (`INSERT … ON CONFLICT DO NOTHING`). A conflict is reported as `SKIPPED` |
| `deterministic-placeholder-v1` | The unchanged `PlaceholderInvestigationProcessor`. Its input is a rebuilt `IncidentCreatedEvent` that passes the same pydantic validation as a stream entry (`to_incident_created`) |
| Stable synthetic `event_id` | `uuid5(BACKFILL_NAMESPACE, str(incident_id))`, where `BACKFILL_NAMESPACE = 19bbb7b0-6502-59cf-a32c-1aba8d636357` (= `uuid5(NAMESPACE_URL, "urn:incident-platform:investigation-backfill")`, hardcoded and pinned by a test). As a version-5 UUID it can't collide with outbox IDs, which are UUID4 |
| Safe to re-run, no duplicates | Only candidates without an investigation are listed, plus `UNIQUE(event_id)` and `UNIQUE(incident_id)` with `ON CONFLICT DO NOTHING` |
| One transaction per incident | One `repository.save()` per incident, each with its own pool connection and commit |
| Counts | `summary: succeeded=N skipped=N failed=N`, plus `not_attempted=N` if PostgreSQL drops mid-run. Exit 0 only if nothing failed |

**Failure handling:**
- A processing error, validation error or FK violation (incident deleted after listing) is logged as `FAILED <id> <reason>`, and the run continues.
- If PostgreSQL becomes unavailable, the run stops: the rest would only time out, and a re-run is safe.
- Before V3 (table missing), the command reports "core-api must apply Flyway migration V3" and exits 1.

### Files

**Created**
- `apps/ai-agent-worker/src/agent_worker/backfill.py`
- `apps/ai-agent-worker/tests/test_backfill.py`: 13 tests on Testcontainers PostgreSQL 17 with core-api's Flyway V1..V3

**Modified**
- `.github/workflows/ci.yml`: adds `--expect tests.test_backfill=13`, so CI fails if these tests skip.
- `README.md`: backfill commands; the test overview now shows 94 Python tests.
- `apps/ai-agent-worker/README.md`: new "Backfill" section and test note.
- `docs/architecture.md`: the roadmap backfill item now says the tool exists; the run is still open.

Not changed: processor, persistence, consumer, models, Java code, migrations, Compose, API contracts, `graphify-out/`. Nothing added for LLM, LiteLLM, MongoDB, Kafka or Debezium.

### Tests (`tests/test_backfill.py`, 13)

| Requirement | Test |
|---|---|
| Dry-run doesn't change the database | `test_dry_run_lists_incidents_without_investigation_and_writes_nothing`: full snapshot before and after is equal; output has the count, ID/service/severity/created_at in `created_at` order, and leaves out the covered incident. Also `test_dry_run_on_fully_covered_database_reports_zero` |
| `--apply` creates investigations | `test_apply_creates_placeholder_investigations_with_synthetic_event_ids`: event_id = UUID5, `COMPLETED`, P1/availability and P3/latency, `processor_version`, `root_cause`/`confidence` NULL |
| `--apply` twice is idempotent | `test_apply_twice_is_idempotent`: second run has 0 candidates, `succeeded=0 skipped=0 failed=0`, and the table snapshot (ids, timestamps) is identical |
| Existing investigation not overwritten | `test_existing_investigation_is_not_overwritten`: the pre-existing row stays byte-identical. Also `test_investigation_created_after_listing_is_skipped_not_overwritten` (race with the worker gives `SKIPPED`; the worker's row is kept) |
| One failure doesn't cancel the others | `test_one_failing_incident_does_not_stop_or_roll_back_the_others[processor_raises / incident_deleted_after_listing]`: 2 created, 1 failed, both neighbours committed. A re-run processes only the missing one. Also `test_apply_exit_code_is_1_when_an_incident_fails` |
| Other | Synthetic ID pinned and stable (`test_synthetic_event_id_is_stable_uuid5_per_incident`); unreachable DB exits 1 for dry-run and apply; missing V3 exits 1 with the Flyway hint |

### Validation

| Command | Result |
|---|---|
| `cd apps/core-api && mvn -B test` | **39/39 passed**, BUILD SUCCESS |
| `cd apps/ai-agent-worker && python -m pytest` | **94/94 passed** (81 + 13 new), 0 skipped |
| CI report check (`--expect tests.test_persistence=8 --expect tests.test_backfill=13`) | 94 passed, 0 skipped, both expectations OK |
| `python -m agent_worker.backfill` (local DB, from `.venv`) | exit 0, see below |
| Same inside the rebuilt worker container (`compose exec ai-agent-worker python -m agent_worker.backfill`) | exit 0, same counts. The image was rebuilt because it predated `backfill.py`; the worker came back healthy |

### Dry-run on the local database (2026-12-08)

```
DRY RUN: nothing is written. Re-run with --apply to create the missing investigations.
incidents: 16 total, 8 with investigation, 8 without investigation
INCIDENT_ID                           SERVICE               SEVERITY  CREATED_AT
6f4f4361-aa66-412a-a014-416b99d7b7f7  checkout              HIGH      2026-12-07T07:50:39.298093+00:00
72bf84a3-a3d0-4b44-9bfa-61abc7a14c65  checkout              HIGH      2026-12-07T09:07:16.261866+00:00
a20773ff-bce2-47f9-8827-47f94af1e0cf  checkout              CRITICAL  2026-12-07T09:25:33.473670+00:00
ae3eab0b-6977-4490-8d0d-3637857431be  checkout              MEDIUM    2026-12-07T09:25:33.666365+00:00
564a83ab-7938-431c-81ce-c9de4f81561d  checkout              MEDIUM    2026-12-07T09:26:42.489969+00:00
56984c71-deb8-44e3-b952-20f3208ef41c  payments              LOW       2026-12-07T09:27:01.962414+00:00
9f2a9fda-4e6f-4d53-acc0-20dadbdc40e2  payments              LOW       2026-12-07T09:28:10.695272+00:00
be9b872a-6c3f-49d1-970f-43a0f244581f  payments              LOW       2026-12-07T09:29:49.962589+00:00
```

These are exactly the 8 pre-V3 incidents noted in Task 004. Before and after the dry-run: incidents 16, investigations 8, `max(updated_at)` unchanged at 2026-12-08 02:59:37.692653+00. Nothing was written.

### Decisions

- **Backfilled rows look like worker rows** (same processor, same `COMPLETED` status, same repository). They are recognisable by their UUID5 `event_id` (`version == 5`); no schema change or marker column was added.
- **Synthetic event id is UUID5 of the incident id** and not of an outbox event. The original outbox event IDs still exist in `outbox_events`, but using them would make a later real redelivery look like a duplicate of a backfill row, which is ambiguous. The fixed namespace keeps the IDs clearly separate.
- **Database unavailable means stop, not continue**: continuing would only collect timeouts. Other errors are per-incident and the run continues.
- **No `--limit` or filter flags**: not required for 8 rows. Easy to add later if needed.

### `--apply` on the local database (run after the user approved it)

```
APPLY: 8 incident(s) without investigation, processor deterministic-placeholder-v1
CREATED  6f4f4361-aa66-412a-a014-416b99d7b7f7  event_id=8e086dc1-5065-5f93-bedf-6ea2233d4aca  P2 error-rate
CREATED  72bf84a3-a3d0-4b44-9bfa-61abc7a14c65  event_id=fd291992-8351-5f67-bb90-f7b6ee8cc013  P2 availability
CREATED  a20773ff-bce2-47f9-8827-47f94af1e0cf  event_id=858f9827-12ae-513a-afe4-a2039ce2e9ea  P1 availability
CREATED  ae3eab0b-6977-4490-8d0d-3637857431be  event_id=80eb1ca8-2df0-588a-a69d-f872c48a5eda  P3 latency
CREATED  564a83ab-7938-431c-81ce-c9de4f81561d  event_id=0645f929-6821-5c03-b94c-1476cea7e129  P3 latency
CREATED  56984c71-deb8-44e3-b952-20f3208ef41c  event_id=39d4fc3a-6df2-5255-9317-40df68354af5  P4 availability
CREATED  9f2a9fda-4e6f-4d53-acc0-20dadbdc40e2  event_id=aeb0eb64-0890-556c-9be2-ac19c01e7386  P4 availability
CREATED  be9b872a-6c3f-49d1-970f-43a0f244581f  event_id=3200ae7e-27b7-575d-98f5-3931b0627b29  P4 availability
summary: succeeded=8 skipped=0 failed=0      (exit 0)
```

Dry-run afterwards: `incidents: 16 total, 16 with investigation, 0 without investigation` (exit 0).
API check: `GET /api/v1/incidents/6f4f4361-…/investigation` returns 200 with `COMPLETED`, P2 error-rate, `processorVersion` `deterministic-placeholder-v1`, and `eventId` `8e086dc1-…` (UUID5).

### Blockers / next step

- No blockers. Every incident in the local database now has an investigation.
- Next in the agreed order: retry limit and poison-event handling → review untracked files → initial commit → LiteLLM.

---


## Backlog: CI pipeline (GitHub Actions)

Date: 2026-12-08 · Scope: `work/next-steps.md` item "Add CI" · Status: **Workflow written; every job's steps run locally and pass. Not yet run on GitHub (no commit or remote; it will run on the first push). No commit.**

### Files

**Created**

- `.github/workflows/ci.yml`: three parallel jobs on `ubuntu-24.04`. Triggers: push to `main`/`master`, `pull_request`, `workflow_dispatch`. `permissions: contents: read`; checkout with `persist-credentials: false`; concurrency cancels superseded runs.
  - `compose`:
    - `docker compose version`;
    - `config -q` for the default and `--profile worker` setups;
    - a check that the default services are exactly `postgres redis`.
  - `java`:
    - `actions/setup-java@v6` (Temurin 25, `cache: maven` keyed on `apps/core-api/pom.xml`);
    - `docker info`;
    - `mvn -B test`;
    - report check with `--expect` for the 6 Testcontainers classes (22 tests);
    - surefire reports uploaded on failure.
  - `python`:
    - `actions/setup-python@v7` (3.14, `cache: pip` keyed on `pyproject.toml`);
    - `docker info`;
    - `pip install -e ".[dev]"`;
    - `python -m pytest --junitxml=test-results/junit.xml`;
    - report check with `--expect tests.test_persistence=8`;
    - JUnit report uploaded on failure.
- `.github/scripts/check_test_reports.py` (stdlib only). Reads JUnit XML (Surefire or pytest) and fails when any test was skipped or failed, when no tests were found, or when a named class/module executed fewer tests than `--expect NAME=COUNT`.

**Modified**

- `README.md`
  - Layout entry for the CI workflow.
  - "Test" section rewritten: local commands for Java, Python and Compose, and what each suite covers (39 / 81 tests).
  - New "CI" section: jobs, report check, security, and how to run the same check locally.
- `.gitignore`: adds `test-results/` (pytest JUnit output).

Not changed: application source, tests, migrations, Docker Compose, API contracts, `docs/architecture.md` (not needed), `graphify-out/` (still ignored).

### Why a report check?

The integration tests skip themselves when Docker is unavailable:
- Java uses `@Testcontainers(disabledWithoutDocker = true)`;
- Python uses `pytest.mark.skipif`.

Both runners then exit 0, so CI would pass green without running them. Changing the tests to fail instead would hurt local use, so CI enforces it from outside:
- an explicit `docker info` step fails early if Docker is missing;
- the report check rejects any skipped test and checks the minimum counts per Testcontainers class/module.

Proven by a negative test: running `tests/test_persistence.py` with `DOCKER_HOST=tcp://127.0.0.1:1` makes pytest report "8 skipped", exit 0. The checker then exits **1** with `tests.test_persistence: 0 executed (expected >= 8) TOO FEW` plus one `::error::` line per skipped test.

### Action versions

These were checked against the live GitHub tags with `git ls-remote`, and the inputs against each `action.yml`: `actions/checkout@v7`, `actions/setup-java@v6`, `actions/setup-python@v7`, `actions/upload-artifact@v7`. All four use **node24**, so there are no Node 20 deprecation warnings. Every input used (`cache`, `cache-dependency-path`, `persist-credentials`, `if-no-files-found`, `retention-days`) exists in those versions.

### Commands and results (local run of each CI job, foreground, in workflow order)

| Job / step | Command | Result |
|---|---|---|
| lint | `actionlint` via Docker image `rhysd/actionlint` | **Not run: blocked by the local permission policy.** Fallback: YAML parsed with PyYAML; triggers, permissions, jobs and steps as intended |
| compose | `docker compose version` | v5.7.1 |
| compose | `docker compose -f infra/docker-compose.yml config -q` | OK |
| compose | `docker compose -f infra/docker-compose.yml --profile worker config -q` | OK |
| compose | default services check | `postgres redis`, OK |
| java | `docker info` | Docker 29.9.3 |
| java | `mvn -B clean test` (`clean` stands in for CI's fresh checkout) | **39/39 passed, 0 skipped**, BUILD SUCCESS, 41 s |
| java | `check_test_reports.py --expect … target/surefire-reports/TEST-*.xml` | 11 reports, 39 passed, 0 skipped; 6/6 expectations OK, exit 0 |
| python | fresh venv `py -3.14 -m venv` (Python 3.14.7), not the existing `.venv` | OK |
| python | `pip install -e ".[dev]"` | OK in 42 s (redis 8.2.0, pydantic 2.14.4, psycopg 3.3.9, pytest 9.2.0, fakeredis 2.41.0, testcontainers 4.15.0) |
| python | `python -m pytest --junitxml=test-results/junit.xml` | **81/81 passed, 0 skipped**, 14 s |
| python | `check_test_reports.py --expect tests.test_persistence=8 …` | 81 passed, 0 skipped; `tests.test_persistence: 8 executed`, exit 0 |
| guard | same pytest with `DOCKER_HOST=tcp://127.0.0.1:1`, then the checker | pytest "8 skipped" exit 0; **checker exit 1** (as intended) |

Afterwards I removed the generated `apps/ai-agent-worker/test-results/` and the scratch venv.

### Decisions

- **Enforce from the outside instead of changing the tests.** Local runs without Docker can still skip; CI cannot pass that way.
- `--expect` uses "at least" counts, so adding tests doesn't break CI; removing or disabling integration tests does. When adding integration tests, raise the counts in `ci.yml`.
- Runner pinned to `ubuntu-24.04` instead of `ubuntu-latest`, so image changes are explicit.
- Maven comes from the runner image (Maven 3.9.x on ubuntu-24.04). Locally it was 3.10.2. The pom has no enforcer rule, so 3.9 works.
- Caches: `setup-java` caches `~/.m2/repository` keyed on the pom; `setup-python` caches pip downloads keyed on `pyproject.toml`. Both hold only public artifacts, never credentials.
- Action tags are major versions (`@v7`), not commit SHAs. Pinning to SHAs plus Dependabot is a possible hardening step.

### Blockers / open points

- **The workflow has not run on GitHub yet.** The repository has no commits and no remote, so the first real run happens after the initial commit and push. Local runs cover every step except the runner setup actions themselves (`setup-java`/`setup-python` downloads and caching).
- `actionlint` could not run (permission policy). If you want it: allow it, or run `docker run --rm -v "$PWD:/repo" -w /repo rhysd/actionlint .github/workflows/ci.yml` yourself.

### Next steps (order given by the user)

1. Backfill investigations for the 8 old incidents.
2. Retry limit and poison-event handling.
3. Review all untracked files.
4. Initial commit.
5. LiteLLM integration as the AI processor.

---


## Backlog priority 4: health semantics

Date: 2026-12-08 · Scope: `work/next-steps.md` item 4 ("Decide health semantics") · Status: **Done. Java 39/39, Python 81/81, Compose smoke test including Redis and PostgreSQL outages passed. No commit.**

### Result

| Probe | Checks | Redis down | PostgreSQL down |
|---|---|---|---|
| core-api `/actuator/health` (diagnostic) | all components, listed by status | 503, `redis: DOWN` | 503 (~3.5 s) |
| core-api `/actuator/health/liveness` | `livenessState` only | 200 | 200 (8 ms) |
| core-api `/actuator/health/readiness` (**Compose healthcheck**) | `readinessState` + `db` | **200** | 503 (3.0 s) |
| worker `python -m agent_worker.health` (Compose healthcheck) | Redis ping + consumer group, PostgreSQL + table `investigations` | unhealthy | unhealthy |

### Files

**Modified**

- `apps/core-api/src/main/resources/application.yml`
  - `management.endpoint.health.show-components: always`: the diagnostic view names the failed component (status only, no details).
  - Health group `liveness`: `include: livenessState`.
  - Health group `readiness`: `include: readinessState,db`, so Redis is **not** included.
  - `spring.datasource.hikari.connection-timeout: ${DB_CONNECTION_TIMEOUT_MS:3000}`. See the finding below.
- `infra/docker-compose.yml`
  - core-api healthcheck now uses `curl -fsS http://localhost:8080/actuator/health/readiness`.
  - core-api `depends_on redis` changed from `service_healthy` to `service_started` (startup order only).
  - Adds `DB_CONNECTION_TIMEOUT_MS` passthrough.
  - Worker unchanged: still `depends_on` redis + postgres + core-api healthy, same healthcheck. Comments explain that both dependencies are mandatory.
- `apps/ai-agent-worker/src/agent_worker/health.py`
  - Split into `check_dependencies(client, repository, settings)` (testable) and `check(settings)` (builds real clients).
  - **Bug fix:** the probe's Redis client now has `retry=Retry(NoBackoff(), 0)`. See the finding below.
- `infra/.env.example`: adds `DB_CONNECTION_TIMEOUT_MS=3000`.
- `README.md`
  - Run section uses `/actuator/health/readiness`.
  - Endpoints table has the three health URLs.
  - New "Health semantics" table.
  - Env table has `DB_CONNECTION_TIMEOUT_MS`.
- `docs/architecture.md`: startup order, new "Health semantics" section, endpoint list.
- `apps/ai-agent-worker/README.md`: health check section.

**Created**

- `apps/core-api/src/test/java/com/incidentplatform/core/health/HealthIntegrationTest.java` (3 tests, all dependencies up):
  - the diagnostic view lists `db` and `redis` as UP;
  - readiness contains `db` and `readinessState` but **no** `redis`;
  - liveness contains neither `db` nor `redis`.
- `apps/core-api/src/test/java/com/incidentplatform/core/health/HealthWithoutRedisIntegrationTest.java` (3 tests). Its own context runs only PostgreSQL, with Redis pointed at `127.0.0.1:1`:
  - diagnostic view returns 503, `redis` DOWN, `db` UP;
  - readiness and liveness return 200;
  - POST incident returns 201. After `publishPending()`, the outbox row is unpublished with `attempts > 0` and `last_error` set, and readiness is still 200.
- `apps/ai-agent-worker/tests/test_health.py` (10 tests):
  - all up means no problems;
  - Redis down (`FakeServer.connected = False`) means unhealthy;
  - PostgreSQL down means unhealthy;
  - both down reports both;
  - table missing, consumer group missing and stream missing each make it unhealthy;
  - `main()` exit code and output (2 cases);
  - real clients against closed ports exit 1 in **under 8 s**.

API contracts for incident and investigation were not changed. No outbox or investigation logic changed. `graphify-out/` was not touched.

### Findings fixed along the way

1. **Worker probe took ~27 s when Redis was unreachable.** `health.py` built its Redis client with redis-py's default retries, which `main.build_client` had already turned off. That is longer than the 10 s healthcheck timeout. Measured on Windows: Redis 27.1 s before, ~2 s after; the whole probe took 5 s with both dependencies down. The new test asserts it stays under 8 s.
2. **core-api readiness hung while PostgreSQL was down.** The `db` indicator waited for Hikari's default 30 s `connection-timeout`, so curl gave up after 10 s with no response. Docker still marked it unhealthy, but only through the probe timeout. With a 3 s timeout, readiness answers **503 in 3.0 s**. API requests during a database outage now fail after 3 s instead of 30 s; the status code is unchanged (500).

### Validation

| Command | Result |
|---|---|
| `docker compose -f infra/docker-compose.yml config -q` | OK; default services still `postgres redis` |
| `... --profile worker config -q` | OK |
| `... --profile worker build` | both images built |
| `... --profile worker up -d --wait` | rc 0 in 36 s; all 4 healthy |
| `mvn -B test` | **39/39 passed** (33 + 6 new), BUILD SUCCESS. Re-run after the Hikari change: 39/39 |
| `.venv/Scripts/python -m pytest` | **81/81 passed** (71 + 10 new) |

### Smoke test (main stack)

1. **All up.**
   - `/actuator/health` returns 200 with components `db, diskSpace, livenessState, ping, readinessState, redis, ssl`, all UP.
   - `/readiness` returns 200 with `{db, readinessState}`; `/liveness` returns 200 with `{livenessState}`.
   - POST incident `1be0b92b-…` → GET investigation 200 (`COMPLETED`, P2 error-rate).
2. **Redis stopped.**
   - `/actuator/health` 503 with `redis: DOWN`; `/readiness` 200; `/liveness` 200.
   - POST incident returned **201** (`53bf5f89-…`); its outbox row was unpublished with `attempts=2`.
   - The worker probe reported "redis: unreachable". After 38 s: **core-api healthy, worker unhealthy**.
3. **Redis started.**
   - The incident created during the outage got its investigation (200 after ~30 s), via the outbox retry and worker reconnect.
   - All probes back to 200; both containers healthy; worker restart count 0.
4. **PostgreSQL stopped.**
   - `/readiness` 503 in 3.0 s; `/actuator/health` 503; `/liveness` 200; GET incident 500 in 3.0 s.
   - Worker probe exit code 1 with "postgresql: PoolTimeout".
   - After ~42–52 s: core-api **unhealthy**, worker **unhealthy**.
5. **PostgreSQL started.**
   - Both healthy again within ~10–25 s, restart counts 0.
   - Worker probe printed "ready". A new POST → GET investigation returned 200.
   - Final `up -d --wait` rc 0; pending entries 0.

### Decisions

- Redis is excluded from core-api readiness: no request path touches Redis, and the outbox gives durability while Redis is down. Redis problems still show in the diagnostic `/actuator/health`.
- Liveness has no external dependencies, so a dependency outage never causes a restart loop. (Compose doesn't restart on unhealthy anyway, but Kubernetes would.)
- `depends_on redis: service_started` for core-api, so a Redis outage at startup doesn't block the API either. The worker still requires Redis to be healthy.
- `show-components: always` without `show-details`: component names and status only, no hosts, versions or errors exposed.

### Notes / blockers

- No blockers.
- After a PostgreSQL outage, core-api returns to `healthy` only at its next healthcheck (interval 10 s). An `up -d --wait` run in that window fails with "dependency failed to start: core-api is unhealthy". Waiting about 10 s and repeating returns rc 0.
- The planned order of the next steps, as given by the user: 1) CI for Java + Python, 2) backfill investigations for the 8 old incidents, 3) retry limit and poison-event handling, 4) initial commit after review, 5) LiteLLM as the first AI processor. `work/next-steps.md` was left for Codex to update.

---


## Backlog priority 1: core-api in Docker Compose (profile `worker`)

Date: 2026-12-08 · Scope: `work/next-steps.md` priority 1 · Status: **Done. Fresh startup applies V1–V3 with no manual core-api run. Java 33/33, Python 71/71. No commit.**

```text
docker compose --profile worker up -d --build --wait
  → postgres + redis healthy
  → core-api starts, Flyway V1..V3, GET /actuator/health UP → healthy
  → ai-agent-worker starts (depends_on core-api: service_healthy) → healthy
  → POST incident → investigation stored → GET investigation 200
```

### Files

**Created**

- `apps/core-api/Dockerfile`: multi-stage build.
  - Build stage `maven:3.9-eclipse-temurin-25` runs `dependency:go-offline` as a cached layer, then `package -DskipTests`, then Spring Boot `jarmode=tools extract --layers --launcher`.
  - Runtime stage `eclipse-temurin:25-jre`: one image layer per Boot jar layer, non-root uid 10001, exec-form `JarLauncher` (SIGTERM goes to the JVM), `-XX:MaxRAMPercentage=75`.
  - `curl` is installed only for the healthcheck, because the JRE image doesn't include it (checked).
- `apps/core-api/.dockerignore`: excludes `target/` and IDE files.

**Modified**

- `infra/docker-compose.yml`
  - New `core-api` service in profile `worker`.
    - Env: `POSTGRES_*`/`REDIS_*` point at the Compose services, using container ports. `SERVER_PORT=8080` is fixed inside the container. Outbox settings come from env with the same defaults as before.
    - Host port: `${CORE_API_PORT:-8080}`.
    - `depends_on`: postgres and redis, both `service_healthy`.
    - Healthcheck: `curl -fsS http://localhost:8080/actuator/health`, interval 10s, timeout 5s, retries 5, start_period 60s.
    - `restart: unless-stopped`, `stop_grace_period: 30s`.
  - `ai-agent-worker`: adds `depends_on core-api: service_healthy`. Its own readiness gate (table `investigations`) is kept as the second check.
- `infra/.env.example`: adds `CORE_API_PORT=8080`.
- `README.md`
  - "Run locally": full-stack command and startup order; the infrastructure-only option is kept.
  - Warns about the port-8080 conflict and adds `CORE_API_PORT` to the env table.
  - The investigation note now describes the Compose ordering instead of "core-api must run once".
  - The logs command now includes core-api.
- `docs/architecture.md`: Compose profile and startup order; the ownership note is updated.
- `apps/ai-agent-worker/README.md`: Compose usage and readiness note.

Not changed: Java/Python source, the API contract, outbox and investigation logic, migrations, tests, `graphify-out/`, and `work/next-steps.md` (Codex's file).

### Validation

| # | Command / check | Result |
|---|---|---|
| 1 | `docker compose -f infra/docker-compose.yml config -q` | OK; `config --services` → `postgres redis` (default unchanged) |
| 1b | `... --profile worker config -q` / `--services` | OK → `postgres redis core-api ai-agent-worker` |
| 2 | `... --profile worker build` | Both images built |
| 3 | `... --profile worker up -d --wait` | rc 0 in 42 s; all 4 services `healthy` |
| 4 | `GET /actuator/health` | `200 {"status":"UP","groups":["liveness","readiness"]}` |
| 5 | `POST /api/v1/incidents` (payments, MEDIUM, "p99 latency high") | 201, id `23414575-bce2-43f5-aca1-3aff789fdc51` |
| 6 | `GET /api/v1/incidents/{id}/investigation` | 200 after ~0.5 s: `COMPLETED`, `P3`, `latency`, `deterministic-placeholder-v1`; unknown id returns 404 "Incident not found" |
| 7 | `cd apps/core-api && mvn -B test` | **33/33 passed**, BUILD SUCCESS |
| 8 | `cd apps/ai-agent-worker && .venv/Scripts/python -m pytest` | **71/71 passed** |

### Fresh-startup proof (empty volumes, no manual core-api)

To avoid deleting the existing `incident-platform` data volumes, I started a separate throwaway Compose
project: `-p incident-platform-fresh`, host ports 55432/56379/58080 via `POSTGRES_PORT`/`REDIS_PORT`/`CORE_API_PORT`.

- Before the start, the project had no volumes. `up -d --wait` returned with all 4 services healthy in 70 s.
- `flyway_schema_history`: `1 create incidents`, `2 create outbox events`, `3 create investigations`, all `success = t`.
- core-api log: "Migrating schema … 1 / 2 / 3", then "Successfully applied 3 migrations … now at version v3", then "Started CoreApiApplication in 35 s".
- Order: core-api container started 02:34:19; the worker started 02:35:05, after core-api was healthy. The worker logged "dependencies ready (redis, postgresql)" with no "unavailable" attempts.
- `/actuator/health` UP. POST CRITICAL incident `0400aae6-…` → GET investigation 200 after ~0.5 s (`P1`, `availability`).
- Cleanup: `down -v` for **that throwaway project only**, plus its two images removed. The main project was not touched.

On the main (existing) stack, Flyway logged "Successfully validated 3 migrations … Schema is up to date".

**Graceful stop:** `docker stop core-api` took 2 s, exit code 143 (SIGTERM) after Spring closed JPA and Hikari. `up -d --wait` brought it back to healthy.

### Decisions

- **core-api is in profile `worker`, not the default.** This keeps the default `up` = postgres + redis, so the IDE/Maven workflow on host port 8080 still works.
- **core-api also waits for Redis to be healthy**, because `/actuator/health` includes the Redis indicator and would otherwise report 503 during startup.
- **Healthcheck on `/actuator/health`**, as required. Consequence: if Redis goes down, core-api turns unhealthy even though it keeps accepting incidents (backlog item 4, health semantics). The worker's `depends_on` only gates startup, so a running worker is not affected.
- **Tests are not run in the image build** (Testcontainers needs Docker). `mvn -B test` stays a separate step.
- `start_period: 60s`: cold startup was 35 s on Docker Desktop.

### Blockers

None.
- Docker Desktop was not running at the start. I started it (`Docker Desktop.exe`).
- After that restart, the main stack's postgres and redis had been stopped since the last Docker shutdown, and the worker showed unhealthy. `up --wait` fixed this.

### Follow-ups

- Health semantics (backlog item 4). The core-api healthcheck could use `/actuator/health/readiness`, or the Redis indicator could leave readiness, if Redis outages should not mark the container unhealthy.
- Any `pom.xml` change re-downloads all Maven dependencies in the image build. A BuildKit cache mount (`--mount=type=cache,target=/root/.m2`) would avoid that.

---


## Task 004: Durable investigation storage in PostgreSQL

Date: 2026-12-07 · Scope: `work/claude-task-004.md` · Status: **Done. Compose OK, Java 33/33, Python 71/71, Docker smoke test passed. No commit.**

Flow now implemented end to end:

```text
Incident API → PostgreSQL outbox → Redis Stream → Python worker → PostgreSQL investigation → GET investigation
```

Review note: the repository still has no commits, so `git diff` is empty and everything is untracked.

### Requirements → implementation

| # | Requirement | Where / how | Verified by |
|---|---|---|---|
| 1 | Flyway V3 `investigations` table | `V3__create_investigations.sql` | `InvestigationIntegrationTest` (constraints), `test_persistence.py` (applies V1..V3), smoke test (Flyway history V1–V3 success) |
| 2 | Worker saves result before XACK | `redis_consumer.StreamConsumer.handle`: `repository.save()` commits, then `XACK` | `test_completed_investigation_is_saved_before_ack` (checks pending list inside the save hook) |
| 3 | Idempotency by `event_id`, DB is source of truth | `UNIQUE(event_id)` + `INSERT … ON CONFLICT DO NOTHING RETURNING id`; pre-check `exists_for_event` | consumer duplicate tests, `test_duplicate_event_id_does_not_create_a_second_investigation`, smoke test (re-added event → 1 row) |
| 4 | DB failure leaves event pending | `DatabaseUnavailableError` → no XACK, lock released, backoff + readiness re-check | `test_database_failure_leaves_entry_pending_and_releases_lock`, `test_entry_pending_after_database_failure_is_stored_once_database_is_back`, smoke test (PostgreSQL stopped) |
| 5 | Worker PostgreSQL health/readiness | `check_ready()` (Redis ping + group, PostgreSQL + `to_regclass('public.investigations')`); `python -m agent_worker.health`; Compose healthcheck | `test_check_ready_*`, smoke test (`up --wait` healthy) |
| 6 | `GET /api/v1/incidents/{id}/investigation` read-only, 200/404 problem detail | `investigation` package in core-api (`@Immutable` entity, `Repository` without writes) | `InvestigationControllerTest` (4), `InvestigationIntegrationTest` (9), smoke test |
| 7 | Compose, README, architecture docs | `infra/docker-compose.yml`, `README.md`, `apps/ai-agent-worker/README.md`, `docs/architecture.md` | `config -q` OK |
| 8 | Processor stays deterministic placeholder | unchanged `processor.py`; `processor_version = deterministic-placeholder-v1`, `root_cause`/`confidence` NULL | `test_processor.py`, smoke test response |

### Migration V3 (`apps/core-api/src/main/resources/db/migration/V3__create_investigations.sql`)

Table `investigations`: `id` UUID PK, `incident_id` UUID NOT NULL (FK → `incidents(id)`, UNIQUE),
`event_id` UUID NOT NULL (UNIQUE), `status` VARCHAR(20) (CHECK `COMPLETED`/`FAILED`), `summary` TEXT NOT NULL,
`root_cause` TEXT NULL, `confidence` NUMERIC(4,3) NULL (CHECK 0–1), `recommended_actions` JSONB NOT NULL
DEFAULT `'[]'` (CHECK is array), `priority` VARCHAR(10), `category` VARCHAR(50), `processor_version`
VARCHAR(100) NOT NULL, `created_at`/`updated_at` TIMESTAMPTZ DEFAULT `now()` (CHECK `updated_at >= created_at`).
The unique constraints double as the lookup indexes. Purely additive; V1/V2 untouched.

### Files

**Created**

- `apps/core-api/src/main/resources/db/migration/V3__create_investigations.sql`
- `apps/core-api/src/main/java/com/incidentplatform/core/investigation/` — `Investigation.java`, `InvestigationStatus.java`, `InvestigationRepository.java`, `InvestigationService.java`, `InvestigationResponse.java`, `InvestigationController.java`, `InvestigationNotFoundException.java`
- `apps/core-api/src/test/java/com/incidentplatform/core/investigation/` — `InvestigationControllerTest.java`, `InvestigationIntegrationTest.java`
- `apps/ai-agent-worker/src/agent_worker/persistence.py` — repository protocol, `PostgresInvestigationRepository`, `build_pool`, error types
- `apps/ai-agent-worker/src/agent_worker/health.py` — CLI readiness check (Compose healthcheck)
- `apps/ai-agent-worker/tests/test_persistence.py` — Testcontainers PostgreSQL with core-api's Flyway scripts

**Modified**

- `apps/ai-agent-worker/src/agent_worker/config.py` — `POSTGRES_*`, `POSTGRES_CONNECT_TIMEOUT_S`, `RECONNECT_*` (old `REDIS_RECONNECT_*` accepted as fallback); `PROCESSED_TTL_SECONDS` removed
- `apps/ai-agent-worker/src/agent_worker/redis_consumer.py` — save-before-ack, DB-backed idempotency, PostgreSQL outages as retryable dependency failures, readiness gate; Redis processed marker removed
- `apps/ai-agent-worker/src/agent_worker/main.py` — builds the pool/repository, closes them on shutdown
- `apps/ai-agent-worker/pyproject.toml` — `psycopg[binary,pool]>=3.2`; dev `testcontainers>=4.8`
- `apps/ai-agent-worker/tests/conftest.py` — `FakeInvestigationRepository`
- `apps/ai-agent-worker/tests/test_redis_consumer.py` — rewritten for the new flow (26 tests)
- `apps/ai-agent-worker/README.md`, `README.md`, `docs/architecture.md`
- `infra/docker-compose.yml` — worker: `POSTGRES_*` env, `depends_on` postgres healthy, healthcheck `python -m agent_worker.health`

Not changed: `IncidentController`, outbox code, V1/V2 migrations, Redis consumer-group/outbox behavior, `graphify-out/`.

### Commands and test results

| Command | Result |
|---|---|
| `docker compose -f infra/docker-compose.yml --profile worker config -q` | OK |
| `docker compose -f infra/docker-compose.yml config -q` / `config --services` | OK; default services still only `postgres`, `redis` |
| `cd apps/core-api && mvn -B test` | **33/33 passed**, BUILD SUCCESS (20 existing + 4 `InvestigationControllerTest` + 9 `InvestigationIntegrationTest`) |
| `cd apps/ai-agent-worker && .venv/Scripts/python -m pytest` | **71/71 passed** (models 24, processor 13, consumer 26, persistence 8 with Testcontainers) |
| Scope grep (litellm/openai/anthropic/hermes/guardrails/kafka/mongo/debezium) in apps + infra | no matches |

### Smoke test (Docker, Compose stack + core-api jar)

1. core-api started; `flyway_schema_history` shows V1, V2, V3 successful. Worker image rebuilt; `--profile worker up --wait` → worker healthy.
2. **Full flow**: POST incident `06c7798d-147e-427d-a4ca-3b868e2734cd` → GET investigation **200** within ~100 ms: `COMPLETED`, `P1`, `latency`, `processorVersion` `deterministic-placeholder-v1`, `rootCause`/`confidence` null.
3. **Unknown incident** → 404 `Incident not found`.
4. **Worker stopped**: POST incident `d336ef4a-…` → GET 404 `Investigation not found`; worker started → GET 200 within ~2 s.
5. **PostgreSQL stopped** while an event was re-added to the stream: entry stayed pending (1); worker logged `postgresql unavailable (attempt 1/10)`, then `dependencies ready` / `restored`; entry reclaimed after ~30 s and stored; GET for incident `ba507fb6-…` → 200.
6. **Duplicate event** re-added: log `duplicate event acknowledged, investigation already stored`; row count for event `66899551-…` stayed 1.
7. Final state: 3 investigations, 11 incidents, pending 0, worker healthy with 0 restarts. core-api stopped; Compose containers left running (started by the user).

Smoke-test note: one of my ad-hoc shell queries used an ambiguous `created_at`, which re-added the first stored event instead of the intended one; the scenario was verified against that incident (`ba507fb6-…`). Harness mistake only, no product issue.

### Decisions

- **PostgreSQL is the source of truth for idempotency.** `ON CONFLICT DO NOTHING` (no target) covers both unique constraints; "no row inserted" = duplicate → XACK. The Redis `agent-worker:processed:*` marker and its TTL were removed; the Redis lock is kept only to avoid concurrent duplicate work.
- **Commit before XACK.** A crash between them leaves the entry pending; the retry sees the row and just acks.
- **DB outage = retryable dependency failure** (same backoff/attempt budget as Redis, then exit 1 for Docker restart); readiness re-checked before polling again.
- **FK violation (incident missing) → dead-letter**, other `IntegrityError`/`DataError` too: retrying cannot fix them.
- **`UNIQUE(incident_id)`**: one investigation per incident (one `incident.created` per incident). `FAILED` status is in the schema but reserved; the worker writes only `COMPLETED`.
- Extra columns `priority` and `category` keep the placeholder output explicit instead of hiding it in JSON.
- **Read-only API**: `@Immutable` entity + Spring Data `Repository` with only `findByIncidentId`; separate `InvestigationController` so `IncidentController` is unchanged. 404 titles differ ("Investigation not found" vs "Incident not found") so clients can tell "not yet" from "unknown".
- **Flyway stays owned by core-api.** The worker never creates schema; its readiness waits for table `investigations`.
- psycopg 3 pool: `min_size=1`, `max_size=2`, opened without waiting, connection check on checkout, timeout = `POSTGRES_CONNECT_TIMEOUT_S`.
- Reconnect env names generalized to `RECONNECT_*` (old `REDIS_RECONNECT_*` still read).

### Blockers

None.

### Follow-ups

- Backfill: the 8 incidents created before V3 have no investigation (their events were acked by the Task 003 worker).
- Max delivery count → write `FAILED` investigation or dead-letter after N attempts.
- Add core-api to Compose so migrations run without a manual start (worker stays unhealthy until V3 exists).
- CI pipeline running both test suites.
- Still open from earlier tasks: `/actuator/health` returns 503 while Redis is down; field-level validation error details; Maven wrapper.
- `apps/core-api/target/` was recreated by `mvn test` (build output, not source).

---


## Task 003: Python worker consuming `incident.created`

Date: 2026-12-07 · Scope: `work/claude-task-003.md` · Status: **Done. Compose OK, Java 20/20, Python 57/57. No commit.**

Review note: the repository still has no commits, so `git diff` is empty and everything is untracked.
New in this task: `apps/ai-agent-worker/` (all files) plus the modified files listed below.

### Required behavior → implementation

| # | Requirement | Where / how | Verified by |
|---|---|---|---|
| 1 | Redis via `REDIS_HOST`/`REDIS_PORT` | `config.Settings.from_env`, `main.build_client` | e2e (container uses `REDIS_HOST=redis`) |
| 2 | Stream `incident.created` | `Settings.stream_key` | tests, e2e |
| 3 | Consumer group `incident-investigators` | `StreamConsumer.ensure_group` (`XGROUP CREATE … 0 MKSTREAM`, BUSYGROUP tolerated) | `test_ensure_group_is_idempotent_and_starts_from_beginning`, e2e `XINFO GROUPS` |
| 4 | Configurable consumer name | `CONSUMER_NAME` (default `<hostname>-<pid>`) | e2e log `consumer=e6a78fdaefb5-1` |
| 5 | Envelope parse + validation | `models.parse_stream_entry` / `to_incident_created` (pydantic v2) | `test_models.py` (24 tests) |
| 6 | Unsupported types without crashing | `UnsupportedEventTypeError` → dead-letter + XACK, loop continues | `test_unsupported_event_type_is_dead_lettered_and_worker_continues`, e2e |
| 7 | Deterministic placeholder processor | `processor.PlaceholderInvestigationProcessor` (`ai_generated: false`) | `test_processor.py` (13 tests) |
| 8 | Idempotency by `eventId` | `agent-worker:processed:{eventId}` + `agent-worker:lock:{eventId}` | 4 tests + e2e real duplicate |
| 9 | Ack only after success | `SET processed` + `XACK` + `DEL lock` in one MULTI/EXEC | `test_successful_processing_stores_result_and_acknowledges` |
| 10 | Pending on failure | Exception → no XACK, lock released; `XAUTOCLAIM` retries | `test_failed_processing_leaves_entry_pending_without_result`, `test_failed_entry_is_reclaimed_and_retried_until_success`, `test_pending_entry_of_a_dead_consumer_is_taken_over` |
| 11 | Connection loss: bounded backoff, clear logs | `StreamConsumer.run`: 1→2→4…≤30 s, 10 attempts, then exit 1 | 4 tests + e2e 20 s outage |
| 12 | Graceful SIGINT/SIGTERM | `main.install_signal_handlers` + `threading.Event`; interruptible backoff | 3 tests + e2e `docker stop`: 1 s, exit code 0 |

### Files

**Created: `apps/ai-agent-worker/`**

| File | Purpose |
|---|---|
| `pyproject.toml` | hatchling; deps `redis>=5.2`, `pydantic>=2.10`; dev `pytest`, `fakeredis`; pytest `pythonpath=src` |
| `README.md` | Consumption flow, idempotency, configuration table, run/test |
| `Dockerfile`, `.dockerignore` | `python:3.14-slim`, non-root user, exec-form CMD (PID 1 receives SIGTERM) |
| `src/agent_worker/__init__.py` | Package version |
| `src/agent_worker/config.py` | Frozen `Settings` from env, validated |
| `src/agent_worker/models.py` | Envelope + `incident.created` payload models, `InvalidEventError` / `UnsupportedEventTypeError` |
| `src/agent_worker/processor.py` | `InvestigationResult`, `InvestigationProcessor` protocol, placeholder rules |
| `src/agent_worker/redis_consumer.py` | `StreamConsumer`: group setup, poll (XAUTOCLAIM + XREADGROUP), handle, dead-letter, reconnect loop |
| `src/agent_worker/main.py` | `build_client`, signal handlers, `main()` (exit 0 on graceful stop, 1 when Redis stays unreachable) |
| `tests/conftest.py` | Event builders using the exact core-api entry shape (extra helper file, not in the required list) |
| `tests/test_models.py`, `tests/test_processor.py`, `tests/test_redis_consumer.py` | 24 + 13 + 20 tests |

**Modified**

| File | Change |
|---|---|
| `infra/docker-compose.yml` | + `ai-agent-worker` service under **profile `worker`** (build `../apps/ai-agent-worker`, `REDIS_HOST=redis`, depends on healthy redis, `restart: unless-stopped`, `stop_grace_period: 15s`). postgres/redis unchanged; `docker compose config --services` without the profile still lists only `postgres redis` |
| `.gitignore` | + `.venv/`, `__pycache__/`, `.pytest_cache/`, `*.egg-info/` |
| `README.md` | Layout, Python prerequisite, "Python worker (consumer)" section, test commands |
| `docs/architecture.md` | Flow diagram + component table extended; new "Event consumption (Python worker)" section (outcome table, idempotency rule, resilience, placeholder note); roadmap updated |
| `work/claude-report.md` | This section |

**Not modified:** all Java source, SQL migrations, `pom.xml`, Java tests, `graphify-out/`. A
modification-time check under `apps/core-api/src` since the task file was created lists no files.

**Generated, gitignored:** `apps/ai-agent-worker/.venv/`, `__pycache__/`, `.pytest_cache/`, local
image `incident-platform-ai-agent-worker`.

### Commands

```text
python -m venv apps/ai-agent-worker/.venv ; .venv/Scripts/python -m pip install -e ".[dev]"
    -> redis 8.2.0, pydantic 2.14.4, fakeredis 2.41.0, pytest 9.2.0 (Python 3.14.7)
python -m pytest                                    (several runs while developing; see below)
docker compose -f infra/docker-compose.yml config -q
docker compose -f infra/docker-compose.yml config --services            -> postgres redis
docker compose -f infra/docker-compose.yml --profile worker config --services -> + ai-agent-worker
cd apps/core-api && mvn -B test
docker compose -f infra/docker-compose.yml --profile worker build / up -d --wait   (e2e)
java -jar apps/core-api/target/core-api-0.1.0-SNAPSHOT.jar ; curl POST /api/v1/incidents
redis-cli XINFO GROUPS / XPENDING / --scan agent-worker:processed:* / XLEN incident.created.dead-letter
docker compose ... stop redis / start redis ; docker compose ... stop ai-agent-worker
Stop-Process <core-api pid> ; docker compose -f infra/docker-compose.yml --profile worker stop
```

### Test results (final run)

```text
docker compose -f infra/docker-compose.yml config -q   -> OK
cd apps/core-api && mvn -B test                         -> Tests run: 20, Failures: 0, Errors: 0, Skipped: 0, BUILD SUCCESS
cd apps/ai-agent-worker && python -m pytest             -> 57 passed (test_models 24, test_processor 13, test_redis_consumer 20)
```

Required test coverage:

| Required | Tests |
|---|---|
| Envelope validation | `test_models.py`: each of the 6 fields required, bad UUID / timezone-less time / empty type / non-object payload, malformed JSON, stream field vs envelope mismatch, payload rules |
| Deterministic placeholder | `test_same_event_always_gives_identical_result`, priority and category tables, `ai_generated is False` |
| Duplicate `eventId` not processed twice | `test_duplicate_event_id_is_processed_once_and_both_entries_acknowledged`, `test_duplicate_arriving_later_is_not_processed_again`, `test_event_locked_by_another_consumer_stays_pending` |
| Success acknowledges | `test_successful_processing_stores_result_and_acknowledges` |
| Failure does not acknowledge | `test_failed_processing_leaves_entry_pending_without_result`, `test_failed_entry_is_reclaimed_and_retried_until_success` |
| Unsupported types handled safely | `test_unsupported_event_type_is_dead_lettered_and_worker_continues`, `test_invalid_entry_is_dead_lettered_not_retried` (3 cases) |

Test double: `fakeredis` (in-memory, supports streams, consumer groups, XAUTOCLAIM, MULTI). No
running stack is needed for unit tests.

**End-to-end against real Redis 8 + core-api** (needed because fakeredis can differ from real Redis):

| Scenario | Observed |
|---|---|
| Start with existing stream | Group created at `0`; the 2 events from Task 002 smoke tests processed |
| 2 new incidents via POST | Processed within about 1 s; `pending 0`, `lag 0` |
| Real duplicate (same entry re-added) | `duplicate event acknowledged without processing`; processed-key count unchanged |
| Unsupported `incident.resolved` | Dead-lettered, worker continued |
| Redis stopped for 20 s | `attempt 1/10 … 4/10` with 1/2/4/8 s backoff, then `restored after 4 failed attempt(s)`; next event processed; container restarts = 0 |
| `docker stop` (SIGTERM) | `received SIGTERM … worker stopped`; took 1 s; exit code 0 |

### Event-consumer decisions (for Codex review)

1. **Idempotency store = Redis**, because PostgreSQL is out of scope for this task. The
   `processed:{eventId}` key holds the result and is the marker; the de-duplication window is its TTL
   (7 days). A copy arriving later than that would be processed again.
2. **Result + XACK in one MULTI/EXEC.** If the worker crashes before EXEC, nothing is stored and the
   entry stays pending, so it is retried. If it crashes after EXEC, both are done. No state exists
   where an entry is acknowledged but has no result.
3. **Per-`eventId` lock** (`SET NX PX 60s`) for concurrent copies of the same event. Limit: if
   processing ever takes longer than `LOCK_TTL_MS`, a second consumer could process the same event.
   The placeholder takes milliseconds; revisit when real AI processing exists.
4. **Retry via `XAUTOCLAIM`** (idle ≥ 30 s) instead of re-reading only the consumer's own pending
   list. This also recovers entries from crashed consumers. **No maximum delivery count** yet: an
   event that always fails is retried forever every 30 s (logged each time). Follow-up below.
5. **Invalid and unsupported events → dead-letter stream + XACK** (atomic). Retrying them cannot
   succeed, and leaving them pending would loop forever. The dead-letter stream is capped at about
   10 000 entries (`MAXLEN ~`).
6. **Group starts at stream ID `0`** so no event published before the first worker is missed.
7. **redis-py built-in retry turned off** (`Retry(NoBackoff(), 0)`). This was found in the e2e test:
   redis-py 8 silently retries 10 times by default, so a Redis outage produced **no log line at all**.
   With the library retry off, the worker loop owns reconnects: bounded (10 attempts, then exit 1 and
   Docker restart), capped exponential backoff, a WARN per attempt and an INFO on recovery.
8. **Shutdown latency is bounded by `BLOCK_MS`** (2 s): SIGTERM sets a flag, the current entry
   finishes, the blocked XREADGROUP returns, and the loop exits. `stop_grace_period: 15s` leaves
   headroom.
9. **Validation is strict on the contract and lenient on extras**: unknown fields are ignored (so the
   producer can evolve); the `eventId`/`eventType` stream fields must match the envelope;
   `occurredAt` must include a timezone; `payload.incidentId` must equal `aggregateId`.
10. **Compose service behind profile `worker`**, so `docker compose up` behaves exactly as before
    (postgres + redis only). The container's consumer name defaults to its hostname, which is unique
    per container.
11. **Placeholder category rule**: the title is checked before the alert name. This was found in the
    e2e test: "p99 above SLO" with alertname `HighErrorRate` was classified as `error-rate`. Fixed,
    with a regression test.
12. **Python 3.14** (installed version) for local use and the image; `requires-python >=3.12`.

### Blockers

None open. Issues found and fixed during the task:

1. The first pytest run had 54/55 passing: a test asserted an INFO log, but `caplog` only records
   WARNING by default. Fixed in the test.
2. The e2e test revealed hidden redis-py retries (decision 7) and the category ordering bug
   (decision 11). Both fixed and covered by tests.
3. The first e2e duplicate attempt was invalid: my shell parsing of the `XREVRANGE` output produced
   broken JSON. The worker correctly dead-lettered it. The test was repeated by re-adding a real entry
   through redis-py, and the duplicate was handled correctly.

Side effects of the e2e runs (local data only): the `incident.created.dead-letter` stream holds 2
entries (the broken-JSON test and the `incident.resolved` test), and Redis holds about 8
`agent-worker:processed:*` keys (7-day TTL). The Compose services are stopped (volumes kept).

### Follow-ups (suggested)

1. Maximum delivery count (check `XPENDING`'s delivery counter) → dead-letter for poison messages.
2. Remove dead consumers from the group (`XGROUP DELCONSUMER`) when they have no pending entries.
3. Metrics: consumer lag, pending count, dead-letter count, processing outcomes.
4. Durable investigation storage (PostgreSQL) once in scope; then the idempotency marker can move
   there too.
5. Worker CI job (`pip install -e .[dev]` + `pytest`), and possibly one Testcontainers-Redis
   integration test in Python to cover real-Redis behavior in CI.
6. Still open from Task 002: overall `/actuator/health` = 503 while Redis is down.

---

## Task 002.1: architecture documentation sync

Date: 2026-12-07 · Scope: `work/claude-task-0021.md` · Status: **Done. Documentation only; no commit.**

**Change:** rewrote `docs/architecture.md` to describe what Task 002 actually implemented:

- Current flow diagram: HTTP → Core API → one PostgreSQL transaction (`incidents` + `outbox_events`)
  → Redis Streams publisher → `incident.created`.
- PostgreSQL holds incidents and the transactional outbox; incident and outbox row are written in one
  transaction, and the request path does not call Redis.
- Publisher: `FOR UPDATE SKIP LOCKED`, `XADD incident.created`; a row is marked published only after
  Redis returns the entry ID.
- Failure/retry: a failed row stays unpublished, `attempts`/`last_error` are committed, the run stops
  to preserve order, and the next run retries. Known limits are listed (no backoff, no max attempts,
  no dead-letter).
- Delivery is at-least-once; consumers must de-duplicate by `eventId`.
- Event contract: the stream entry fields (`eventId`, `eventType`, `event`), an envelope table
  (`eventId`, `eventType`, `occurredAt`, `aggregateType`, `aggregateId`, `payload`), the
  `incident.created` payload fields, and a JSON example.
- Roadmap: Python worker is the next slice (not implemented; consumer group, `XACK` after processing,
  idempotent on `eventId`). MongoDB, Debezium, Kafka, LiteLLM, Guardrails, AI logic, and GitHub
  automation remain deferred.
- The existing endpoint and data sections are kept (renamed from "Initial …"), and the data section
  gained the outbox table.

**Not changed:** Java, SQL, Maven, Docker Compose, tests, `graphify-out/`, and all other files. A
modification-time check since the task file was created lists only `docs/architecture.md` (before
this report was edited). No duplicate architecture file exists.

**Validation:**

```text
Test-Path docs/architecture.md  -> True
Test-Path architecture.md       -> False
git status --short --branch     -> ## No commits yet on master
                                   ?? .gitignore ?? AGENTS.md ?? CLAUDE.md ?? README.md
                                   ?? apps/ ?? docs/ ?? infra/ ?? work/
git rev-list --all --count      -> 0 (no commit)
```

`mvn test` was not re-run because no code changed; the last result (Task 002) is 20/20 passing.

**Note for Codex:** decision 11 below (overall `/actuator/health` = 503 while Redis is down) is still
open and is not described as intended behavior in `docs/architecture.md`.

---

## Task 002: documentation cleanup + transactional outbox to Redis Streams

Date: 2026-12-07
Scope: `work/claude-task-002.md`
Status: **Done. `docker compose config -q` OK, `mvn -B test` 20/20 pass. No commit created.**

## How to review

The repository still has **no commits**, so `git diff` is empty and every file is untracked. Use
`git status --short --untracked-files=all` and read the files listed in section 2. Claude did not stage
anything.

## 1. Objective and result

| Requirement (`claude-task-002.md`) | Result |
|---|---|
| A. `docs/architecture.md` canonical, README references it | Done |
| A. Compare both architecture files, keep complete content | Done. Content identical; the root file differed only in CRLF line endings and a missing final newline |
| A. Remove root `architecture.md` after confirming | Done (single file `rm`) |
| A. Do not modify `graphify-out/` | Not touched |
| B1. Redis in Compose with healthcheck + persistent volume | `redis:8-alpine`, `redis-cli ping`, volume `redis-data`, AOF on |
| B2. Redis dependency | `spring-boot-starter-data-redis` |
| B3. `V2__create_outbox_events.sql` | Done |
| B4. Outbox row in the same transaction as the incident | `IncidentService.create` (`@Transactional`) → `OutboxEventRecorder.record` (`Propagation.MANDATORY`) |
| B5. Publisher reads unpublished rows and publishes to Redis Streams | `OutboxPublisher` + `OutboxPublishScheduler` → `XADD incident.created` |
| B6. Mark published only after Redis acknowledges | `published_at`/`stream_message_id` set only after XADD returns an entry id |
| B7. Retry-safe, no loss when Redis is down | Row stays unpublished, `attempts`/`last_error` committed, retried on the next poll; checked live (section 4) |
| B8. JSON payload with `eventId`, `eventType`, `occurredAt`, `aggregateId`, `payload` | Yes, plus `aggregateType` |
| Tests for the 4 listed cases | Yes (section 4) |
| README updated with Redis + event flow | Yes |
| Existing API behavior and tests preserved | Yes. All 10 original tests still pass; only their setup changed (see 2.2) |

## 2. Files changed

### 2.1 Created

| File | Purpose |
|---|---|
| `apps/core-api/src/main/resources/db/migration/V2__create_outbox_events.sql` | `outbox_events` table, partial index on unpublished rows, CHECK so that `published_at` and `stream_message_id` are set together |
| `apps/core-api/src/main/java/com/incidentplatform/core/outbox/EventEnvelope.java` | Event envelope record (`eventId`, `eventType`, `occurredAt`, `aggregateType`, `aggregateId`, `payload`) |
| `.../outbox/OutboxEvent.java` | JPA entity; `markPublished`, `recordFailedAttempt` (error truncated to 1000 chars) |
| `.../outbox/OutboxEventRepository.java` | `lockNextUnpublished(limit)`: native `FOR UPDATE SKIP LOCKED` |
| `.../outbox/OutboxEventRecorder.java` | Serializes the envelope (Jackson 3 `JsonMapper`) and saves it; `@Transactional(MANDATORY)` |
| `.../outbox/EventStreamPublisher.java` | Broker port: `publish(streamKey, fields) -> entry id` |
| `.../outbox/RedisStreamPublisher.java` | Redis adapter (`StringRedisTemplate.opsForStream().add`) |
| `.../outbox/OutboxPublisher.java` | One transactional batch: publish in order, stop at the first failure |
| `.../outbox/OutboxPublishScheduler.java` | `@Scheduled` poller; `@ConditionalOnProperty incident-platform.outbox.publisher.enabled` |
| `.../incident/IncidentEvents.java` | `incident.created` factory + `IncidentCreatedPayload` record (event schema separate from the HTTP DTO) |
| `apps/core-api/src/test/java/com/incidentplatform/core/TestcontainersConfiguration.java` | Shared PostgreSQL 17 + Redis 8 containers via `@ServiceConnection` |
| `apps/core-api/src/test/resources/application-test.yml` | `test` profile: scheduled publisher off |
| `.../test/.../outbox/OutboxEventRecorderTest.java` | Unit: event payload shape |
| `.../test/.../outbox/OutboxPublisherTest.java` | Unit: success, failure, retry, error truncation |
| `.../test/.../outbox/OutboxIntegrationTest.java` | Integration: incident + outbox row together; publish to real Redis |
| `.../test/.../outbox/OutboxFailureIntegrationTest.java` | Integration: rollback atomicity; broker failure then retry |

### 2.2 Modified

| File | Change |
|---|---|
| `apps/core-api/pom.xml` | + `spring-boot-starter-data-redis` |
| `apps/core-api/src/main/resources/application.yml` | + `spring.data.redis` (env `REDIS_HOST`/`REDIS_PORT`, 2 s timeouts), + `incident-platform.outbox.publisher.*` |
| `.../incident/IncidentService.java` | Injects `OutboxEventRecorder`; `create` records `incident.created` in the same transaction |
| `infra/docker-compose.yml` | + `redis` service (healthcheck, AOF, `redis-data` volume) |
| `infra/.env.example` | + `REDIS_HOST`, `REDIS_PORT`, `OUTBOX_*` |
| `README.md` | Links `docs/architecture.md`; Redis service, env table, event flow, stream format |
| `.../test/.../IncidentApiIntegrationTest.java` | Setup only: uses the shared `TestcontainersConfiguration` + `test` profile instead of its own PostgreSQL field. Assertions unchanged |
| `.../test/.../incident/IncidentServiceTest.java` | Constructor gets a mock recorder; + 1 test that `incident.created` is recorded for the saved incident. Existing assertions unchanged |
| `work/claude-report.md` | Replaced by this report |

### 2.3 Removed

- `architecture.md` (project root): duplicate of `docs/architecture.md` (same content, CRLF only).

### 2.4 Not modified

`AGENTS.md`, `CLAUDE.md`, `docs/architecture.md`, `work/claude-task*.md`, `work/claude-cleanup-task.md`,
`graphify-out/`, `.github/`.

## 3. Commands executed

```text
diff architecture.md docs/architecture.md                       -> every line differs
diff --strip-trailing-cr <(cat architecture.md; echo) docs/architecture.md -> identical; file: CRLF vs LF
rm architecture.md

docker compose -f infra/docker-compose.yml config -q            -> OK (exit 0)
cd apps/core-api && mvn -B test                                 -> 1st run: 18 pass, 2 errors (test-code bug, see 5.1)
cd apps/core-api && mvn -B test                                 -> 20/20 pass

# Live end-to-end check (publisher enabled)
docker compose -f infra/docker-compose.yml up -d --wait
mvn -q -B -DskipTests package ; java -jar target/core-api-0.1.0-SNAPSHOT.jar
curl POST /api/v1/incidents ; psql outbox_events ; redis-cli XLEN / XREVRANGE incident.created
docker compose -f infra/docker-compose.yml stop redis ; curl POST ... ; psql outbox_events ; curl /actuator/health
docker compose -f infra/docker-compose.yml start redis ; psql outbox_events ; redis-cli XLEN incident.created
Stop-Process <core-api pid> ; docker compose -f infra/docker-compose.yml stop
git status --short --untracked-files=all
```

## 4. Test results

### 4.1 `mvn -B test` (final run)

```text
IncidentControllerTest        Tests run: 5   (unchanged)
IncidentServiceTest           Tests run: 3   (2 existing + 1 new)
IncidentApiIntegrationTest    Tests run: 3   (unchanged assertions)
OutboxEventRecorderTest       Tests run: 1   (new)
OutboxPublisherTest           Tests run: 4   (new)
OutboxIntegrationTest         Tests run: 2   (new)
OutboxFailureIntegrationTest  Tests run: 2   (new)
Tests run: 20, Failures: 0, Errors: 0, Skipped: 0 -> BUILD SUCCESS
```

| Required test | Covered by |
|---|---|
| Incident and outbox row created together | `OutboxIntegrationTest.creatingIncidentWritesIncidentAndOutboxRowTogether` (real DB); `OutboxFailureIntegrationTest.incidentIsRolledBackWhenOutboxWriteFails` (outbox insert fails, so the incident is rolled back); `IncidentServiceTest.createRecordsIncidentCreatedEventForTheSavedIncident` |
| Event payload shape | `OutboxEventRecorderTest.incidentCreatedEventIsStoredAsJsonEnvelope` (exact key set + values); `OutboxIntegrationTest.publisherAppendsEventToRedisStreamAndMarksRowPublished` (shape as read back from Redis) |
| Publisher success marks row published | `OutboxPublisherTest.successfulPublishMarksRowPublishedWithStreamId`; `OutboxIntegrationTest.publisherAppendsEventToRedisStreamAndMarksRowPublished` (real Redis, entry id matches) |
| Publisher failure leaves row unpublished for retry | `OutboxPublisherTest.failedPublishLeavesRowUnpublishedAndStopsBatchForRetry`, `retryAfterFailurePublishesTheSameRow`; `OutboxFailureIntegrationTest.brokerFailureKeepsRowUnpublishedAndCommitsAttemptThenRetrySucceeds` (proves the failed attempt is **committed**, not rolled back) |

### 4.2 Live end-to-end check (real Compose stack, publisher on, PT1S)

| Step | Observed |
|---|---|
| Redis up, POST | 201; within about 3 s the row was `published=t, attempts=0`, stream id `1796634431732-0`; `XLEN incident.created` = 1; entry contains the `eventId`, `eventType` and `event` JSON |
| Redis stopped, POST | **201 still returned**; row `published=f`, `attempts=2`, `last_error="QueryTimeoutException: Redis command timed out"`; `/actuator/health` = 503 |
| Redis started again | Same row `published=t`, `attempts=5`, new stream id; `XLEN` = 2. No event lost |

## 5. Blockers

None open.

1. **First test run: 2 errors, both test-code bugs.** Stubbing the `@MockitoSpyBean` recorder went
   through its `@Transactional(MANDATORY)` proxy. Fixed by stubbing
   `AopTestUtils.getUltimateTargetObject(recorder)`. The second error was the resulting Mockito
   "unfinished stubbing" leaking into the next test. Production code was not changed for this.
2. **One shell command was refused** by the Claude Code safety check because of a malformed helper
   line. It deleted nothing; the same edits were redone with file-edit tools.
3. **IDE diagnostics** ("non-project file", "package org.springframework.data.redis does not exist"):
   the VS Code Java extension has not re-imported `apps/core-api` after the move. Maven is unaffected.
   Fix in the IDE: "Java: Clean Java Language Server Workspace" or import `apps/core-api/pom.xml`.

## 6. Architecture decisions (for Codex review)

1. **Stream key = event type.** `incident.created` events go to Redis Stream `incident.created`, as in
   the task diagram. One stream per event type; no MAXLEN trimming yet (see 7).
2. **The envelope is serialized once, at write time, and stored as `jsonb` in `outbox_events.payload`.**
   The publisher sends it verbatim, so it has no domain knowledge. Side effect: PostgreSQL `jsonb`
   normalizes key order and whitespace; consumers must not rely on key order.
3. **Stream entry = `eventId`, `eventType`, `event` (the JSON envelope).** The two flat fields let
   consumers route and de-duplicate without parsing JSON.
4. **`outbox_events.id` = `eventId`.** It is the de-duplication key end to end.
5. **Atomicity**: `IncidentService.create` is `@Transactional`; `OutboxEventRecorder.record` is
   `Propagation.MANDATORY`, so recording an event outside a transaction fails fast instead of silently
   breaking the outbox guarantee.
6. **Delivery is at-least-once.** If the process dies after XADD but before the DB commit, the event is
   published again. Consumers (the future Python worker) must be idempotent on `eventId`.
7. **The publisher transaction spans the Redis calls.** Rows are locked with `FOR UPDATE SKIP LOCKED`
   for the whole batch, so concurrent instances never publish the same row at the same time. Cost: DB
   row locks are held for the batch duration, bounded by the 2 s Redis command timeout because the
   batch stops at the first failure.
8. **Ordering**: rows are published by `(occurred_at, id)`, and the batch **stops at the first failure**,
   so a later event is never published before an earlier failed one. Trade-off: one permanently
   failing row would block everything after it (head-of-line blocking). There is no max-attempts
   limit or dead-letter yet (see 7).
9. **Retry policy**: fixed poll interval (`PT1S`), no exponential backoff. While Redis is down, every
   poll adds 1 attempt and logs a WARN with a stack trace (`attempts` reached 5 in about 8 s during
   the live check).
10. **Redis timeouts set to 2 s** (`timeout`, `connect-timeout`) so a Redis outage fails fast instead of
    blocking the publisher thread and holding DB locks.
11. **Health**: the auto-configured Redis health indicator is part of `/actuator/health`, so the overall
    status is **503 while Redis is down**, even though the API still accepts incidents. The
    `liveness`/`readiness` probe groups do not include Redis by default. Codex should decide whether
    overall health should ignore Redis (`management.health.redis.enabled=false`) or use a custom group.
12. **Redis persistence**: AOF (`--appendonly yes`) on the `redis-data` volume, so published-but-unconsumed
    stream entries survive a Redis restart.
13. **Event schema separate from the API DTO** (`IncidentCreatedPayload`, not `IncidentResponse`), so the
    API and the event contract can change independently.
14. **Tests**: integration tests run with profile `test` (scheduler off) and call
    `OutboxPublisher.publishPending()` directly, so they don't depend on timing. Containers are shared
    through one `@TestConfiguration`; `OutboxFailureIntegrationTest` gets its own Spring context
    (because of its mock beans) and therefore its own containers.

### Assumptions

- A single event type (`incident.created`) is enough for this slice; aggregate type `incident`.
- `occurredAt` = the incident's `createdAt` (µs precision, UTC, ISO-8601).
- Redis image `redis:8-alpine` (Redis 8 is AGPLv3/RSALv2/SSPLv1 licensed; Valkey would be a drop-in
  alternative if that matters).

## 7. Follow-up tasks (suggested)

1. **Update `docs/architecture.md`** (Codex owns it). It still says "the next slice will add Redis
   Streams"; it should describe the outbox flow, the envelope, and at-least-once delivery.
2. **Max attempts + dead-letter status** for rows that keep failing, to avoid head-of-line blocking.
3. **Exponential backoff and quieter logging** while Redis is down (log the stack trace once per outage).
4. **Stream retention**: `XADD ... MAXLEN ~ N` or periodic `XTRIM`, plus cleanup of old published outbox rows.
5. **Decide on Redis in overall health** (decision 11).
6. **Metrics**: unpublished row count / oldest unpublished age, as a Micrometer gauge.
7. **Python worker slice**: consumer group on `incident.created`, idempotent on `eventId`, `XACK`
   after processing.
8. Carried over from Task 001: field-level validation errors, Maven wrapper, CI with Docker,
   core-api Dockerfile, initial commit after review.
9. **Local Docker leftovers from Task 001** (user's call): stopped container `incident-postgres` and
   volume `self-healingdevopsincidentresponseplatform_postgres-data`.

## Previous tasks (summary)

- **Task 001**: first slice (Spring Boot 4.2 / Java 25, PostgreSQL 17, Flyway V1, health, POST/GET
  incidents, ProblemDetail errors) in `apps/core-api` + `infra/docker-compose.yml`; 10 tests.
- **Cleanup task**: removed the stale empty `core-api/`, ran `git init` (no commit), left
  `graphify-out/` untouched.
