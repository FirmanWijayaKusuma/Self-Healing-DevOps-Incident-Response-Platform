# Self-Healing DevOps & Incident Response Platform

[![CI](https://github.com/FirmanWijayaKusuma/Self-Healing-DevOps-Incident-Response-Platform/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/FirmanWijayaKusuma/Self-Healing-DevOps-Incident-Response-Platform/actions/workflows/ci.yml)

An incident response platform that analyses alerts with AI, proposes a remediation, asks a human for approval, runs it, and verifies that the service recovered.

[Demo](#demo-in-60-seconds) · [Architecture](#architecture) · [Design decisions](#key-design-decisions) · [Quick start](#quick-start) · [Limitations](#roadmap--limitations) · [Operations guide](docs/operations.md) · [Architecture in depth](docs/architecture.md)

## Demo in 60 seconds

`chaos → alert → incident → AI investigation → human approval → restart → RECOVERED`

1. **Chaos.** Half of the checkouts in a demo service start to fail with database timeouts.
2. **Alert → incident.** Prometheus fires, Alertmanager calls the API, and one incident is created per alert episode.

   ![Incident list with severity, investigation status and pending proposals](docs/images/01-incident-list.png)

3. **AI investigation.** The worker adds a metric snapshot from Prometheus. The model answers with a root cause, a confidence and recommended actions, and says what it does not know.

   ![Investigation: the root cause names a database dependency timeout, with 50 % confidence](docs/images/02-investigation-evidence.png)

   ![Evidence: the metrics the AI received, with db_timeout as the top error type](docs/images/02c-evidence-table.png)

4. **Approve → restart → RECOVERED.** A person approves the proposed restart. The worker restarts the service, then waits for the alert to resolve before it reports a recovery.

   ![Approved RESTART_SERVICE: execution SUCCEEDED, recovery RECOVERED](docs/images/03-remediation-recovered.png)

5. **Audit log.** Every step is recorded with its actor.

   ![Audit log from PROPOSED to REMEDIATION_VERIFIED](docs/images/04-audit-log.png)

6. **AI cost.** Tokens, latency and estimated cost are stored for every AI request.

   ![AI cost page: 3 requests, 6,259 tokens, an estimated $0.003942](docs/images/05-ai-cost.png)

The screenshots show real runs on a local stack with DeepSeek. Steps 3 and 4–5 come from two different incidents on the same day. For the incident in steps 4–5, the whole loop took 4 min 32 s from chaos to verified recovery, including the wait for the approval.

## Architecture

```mermaid
flowchart TB
    user(["Operator"])

    subgraph demo["Demo service and monitoring"]
        checkout["checkout-demo"]
        prom["Prometheus"]
        am["Alertmanager"]
    end

    subgraph platform["Platform"]
        dash["dashboard<br/>React on nginx"]
        api["core-api<br/>Spring Boot"]
        pg[("PostgreSQL<br/>data + outbox")]
        redis[["Redis Streams"]]
        worker["ai-agent-worker<br/>Python"]
    end

    subgraph ai["AI"]
        llm["LiteLLM gateway"]
        deepseek["DeepSeek API"]
    end

    prom -->|"scrape metrics"| checkout
    prom -->|"firing / resolved"| am
    am -->|"webhook, INGEST token"| api
    user -->|"review, approve"| dash
    dash -->|"/api proxy"| api
    api -->|"incident + event,<br/>one transaction"| pg
    api -->|"outbox publisher"| redis
    redis -->|"incident.created<br/>remediation.approved"| worker
    worker -->|"fixed PromQL templates"| prom
    worker -->|"sanitized context"| llm
    llm --> deepseek
    worker -->|"investigation, execution,<br/>verification, audit"| pg
    worker ==>|"POST /admin/restart<br/>after approval"| checkout
```

Incidents and approvals are written to PostgreSQL together with their event. A publisher in core-api moves the events to Redis Streams, and the worker consumes them. The thick arrow is the only action that really changes something, and it is off by default. Details: [docs/architecture.md](docs/architecture.md).

## Key design decisions

- **Transactional outbox.** An incident and its event are stored in one database transaction, so neither can exist without the other. If Redis is down, the API still accepts incidents and the events wait.
- **At-least-once delivery with idempotent consumers.** Events can arrive twice; unique constraints in PostgreSQL make sure each one is investigated or executed at most once. Messages are acknowledged only after the result is committed.
- **The AI can only choose from an allowlist.** An executable proposal must be one of five catalog actions with validated parameters, aimed at the incident's own service. The risk level comes from the catalog, never from the model.
- **Human approval and an append-only audit log.** Nothing runs without an approval by a named user. A database trigger refuses updates and deletes on the audit log.
- **One token per user, with roles.** The database stores only a SHA-256 hash of each token. The roles VIEWER, APPROVER, ADMIN and INGEST decide what it may do; the token Alertmanager uses can only submit incidents.
- **Restart without the Docker socket.** Access to the socket is root on the host, so the worker calls a token-protected endpoint and the service restarts itself. The production path would be a Kubernetes rollout restart with a narrow RBAC role ([why](docs/architecture.md#real-restart-without-the-docker-socket)).
- **Recovery is verified separately from execution.** A successful restart does not mean the problem is gone. A separate loop reports RECOVERED only if the alert resolves in time, otherwise NOT_RECOVERED.
- **Prometheus evidence from fixed query templates.** The incident only selects a template; none of its text reaches a query, which rules out PromQL injection. If Prometheus does not answer within 3 seconds, the investigation continues without evidence ([details](docs/architecture.md#metric-evidence-prometheus)).
- **Alert text is untrusted input.** A sanitizer redacts secrets and personal data and filters known prompt-injection phrases. The model's answer must pass a strict schema before it is stored ([details](docs/architecture.md#ai-safety)).
- **AI cooldown.** After a 429, a 503 or a timeout, all workers stop calling the model and back off exponentially. Incidents stay queued, and an outage never counts as a failed attempt.

## AI with vs without evidence

The same alert (`CheckoutDemoHighErrorRate`, 50 % errors) and the same provider (DeepSeek), before and after the worker added Prometheus metrics to the AI's input:

| | Without evidence (Task 008) | With evidence (Task 010) |
|---|---|---|
| Root cause | Empty | "Most likely a database dependency timeout" |
| Confidence | 15 % | 50 % |
| Category | `error-rate` (the symptom) | `dependency` (the suspected cause) |

**The strong result is the root cause.** It can only come from the evidence: `db_timeout` appears in the metric snapshot and nowhere else in the model's input.

**The confidence numbers are weaker evidence.** Each column is a single run, not a benchmark. Between the two, Task 009 also added the alert's `description` and `runbook` to the AI context, so the rise from 15 % to 50 % is not due to the metrics alone. The 50 % is also a sensible answer: the model states that the evidence does not show *why* the database calls time out.

Source: [work/claude-report.md](work/claude-report.md), Tasks 008 and 010.

## Tech stack

| Area | Technology |
|------|------------|
| Core API | Java 25, Spring Boot, Flyway |
| AI worker | Python 3.14 |
| Dashboard | React, Vite, TypeScript, served by nginx |
| Data and events | PostgreSQL, Redis Streams |
| AI | LiteLLM gateway, DeepSeek |
| Monitoring | Prometheus, Alertmanager |
| Delivery | Docker Compose, GitHub Actions |

## Quick start

You need Docker with Compose and a DeepSeek API key. Run everything from the repository root. The bash examples need `openssl`.

**1. Configure.** Copy the example file; `infra/.env` is ignored by git.

```powershell
Copy-Item infra/.env.example infra/.env
```

```bash
cp infra/.env.example infra/.env
```

Edit these lines in `infra/.env`:

```sh
PROCESSOR_MODE=ai
DEEPSEEK_API_KEY=<your DeepSeek API key>
LITELLM_MASTER_KEY=sk-<a long random string>
# Really restart checkout-demo after an approval. Leave these two unchanged to only simulate it.
REMEDIATION_EXECUTOR=hybrid
REMEDIATION_RESTART_TARGETS=checkout-demo=http://checkout-demo:8090
```

**2. Create the two token files** before the first full start. Nothing is printed. The first token lets Alertmanager submit incidents, the second lets the worker restart checkout-demo.

```powershell
docker compose -f infra/docker-compose.yml --profile demo build core-api
$t = (docker compose -f infra/docker-compose.yml --profile demo run --rm core-api create-token --user alertmanager --role INGEST --name alertmanager --expires-days 90 2>$null)[0]
Set-Content -NoNewline -Path infra/secrets/alertmanager-ingest-token -Value $t
$b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
Set-Content -NoNewline -Path infra/secrets/checkout-demo-restart-token -Value ([Convert]::ToBase64String($b))
Remove-Variable t, b
```

```bash
docker compose -f infra/docker-compose.yml --profile demo build core-api
docker compose -f infra/docker-compose.yml --profile demo run --rm core-api create-token --user alertmanager --role INGEST --name alertmanager --expires-days 90 2>/dev/null | head -n 1 | tr -d '\n' > infra/secrets/alertmanager-ingest-token
openssl rand -base64 32 | tr -d '\n' > infra/secrets/checkout-demo-restart-token
```

**3. Start the stack** (the same command in both shells):

```sh
docker compose -f infra/docker-compose.yml --profile worker --profile ai --profile ui --profile demo up -d --build --wait
```

**4. Sign in.** Create your own token, straight to the clipboard, and paste it at http://127.0.0.1:3000.

```powershell
$t = (docker compose -f infra/docker-compose.yml --profile demo run --rm core-api create-token --user demo --role APPROVER --name dashboard --expires-days 30 2>$null)[0]
Set-Clipboard -Value $t; Remove-Variable t
Set-Clipboard -Value " "   # run this after signing in
```

```bash
# clip.exe is for Windows; use pbcopy on macOS, or xclip -selection clipboard on Linux
docker compose -f infra/docker-compose.yml --profile demo run --rm core-api create-token --user demo --role APPROVER --name dashboard --expires-days 30 2>/dev/null | head -n 1 | tr -d '\n' | clip.exe
```

**5. Break something.**

```powershell
Invoke-RestMethod -Method Post http://127.0.0.1:8090/chaos/errors -ContentType 'application/json' -Body '{"rate": 0.5, "errorType": "db_timeout"}'
```

```bash
curl -X POST 127.0.0.1:8090/chaos/errors -H 'Content-Type: application/json' -d '{"rate": 0.5, "errorType": "db_timeout"}'
```

The incident appears after about two minutes. If the AI proposes `RESTART_SERVICE`, approve it and watch the recovery badge. Without an approval, end the chaos with `POST http://127.0.0.1:8090/chaos/reset`.

**Stop** (data is kept): `docker compose -f infra/docker-compose.yml --profile worker --profile ai --profile ui --profile demo down`

Every setting, the full demo walkthrough, Gemini as the provider, running without Docker and troubleshooting: [docs/operations.md](docs/operations.md).

## Testing

| Suite | Tests | Main tools |
|-------|------:|------------|
| core-api | 258 | JUnit, Testcontainers (PostgreSQL, Redis) |
| ai-agent-worker | 814 | pytest, Testcontainers, fake Prometheus and AI gateway |
| checkout-demo | 99 | pytest |
| dashboard | 41 | Vitest, Testing Library, MSW |

CI runs on every push to `main` and on pull requests, and guards more than passing tests:

- **No skipped integration tests.** In the Java and Python jobs, a report check fails the build if any test was skipped or if a key suite ran fewer tests than expected. A runner without Docker therefore fails instead of passing green.
- **Real databases.** Integration tests run against PostgreSQL and Redis in Testcontainers, with the real Flyway migrations.
- **Monitoring config.** `promtool` checks and unit-tests the alert rules; `amtool` checks the Alertmanager config.
- **Compose safety.** Every published port is on 127.0.0.1, remediation is simulated by default, no service gets the Docker socket, and provider keys reach only the LiteLLM container.
- **No AI calls.** The model is mocked, and the worker's tests block real network requests.

How to run each suite and what it covers: [docs/operations.md](docs/operations.md#test).

## Security notes

- **Tokens.** `create-token` shows a new token once, on its standard output; the commands above send it straight to a file or the clipboard. After that it exists only as a hash, and it is never logged.
- **Secrets stay out of git.** `infra/.env` and everything in `infra/secrets/` except its README are ignored. Provider keys are passed only to the LiteLLM container.
- **Ports.** Every published port is bound to 127.0.0.1 only, in every Compose profile; CI fails otherwise. The default PostgreSQL password is for local use and must be changed outside this demo. Redis has no password, which is safe only because it is not exposed.
- **Dashboard.** nginx sends a strict Content-Security-Policy with no inline scripts. Text from alerts and from the AI is rendered as plain text. The token stays in `sessionStorage` for that tab only.
- **No Docker socket.** No service mounts it, and the worker uses no Docker or Kubernetes client and no subprocess. A test enforces this.

## Roadmap / limitations

This is a portfolio project that runs on one machine with Docker Compose. Not there yet:

- **Single sign-on.** Users sign in with a pasted API token; there is no OIDC / Keycloak ([upgrade path](docs/architecture.md#authentication-and-authorization)).
- **Approval rules per risk level.** Any APPROVER can approve any action. HIGH risk needs a reason but no second approver, so HIGH-risk actions are only simulated.
- **Kubernetes executor.** The only real action is the restart of checkout-demo; everything else is simulated.
- **Evidence for more services.** Query templates exist for checkout-demo only. Each new service needs a code change.
- **Stream retention.** The main Redis streams are never trimmed and keep growing. Only the dead-letter streams have a limit.
- **Alerts that stay FIRING.** If the stack is stopped before Alertmanager has sent "resolved", the alert status on the incident can stay FIRING.
- **AI quality is not benchmarked.** The comparison above is one run per variant, with one type of error.
