# checkout-demo

A fake checkout service, the alert source of the self-healing demo (Compose profile `demo`). It has no real
business logic: it exposes Prometheus metrics and chaos switches that make those metrics look like an incident.

## Endpoints

| Method | Path | Notes |
|--------|------|-------|
| GET | `/healthz` | `200 {"status":"ok"}`, or `503` while the `unhealthy` switch is on (Docker healthcheck) |
| GET | `/metrics` | Prometheus text format |
| POST | `/checkout` | One fake checkout: `200 {"status":"ok","orderId"}` or `500` when chaos makes it fail |
| GET | `/chaos` | Current switches: `{"error_rate", "latency_ms", "unhealthy"}` |
| POST | `/chaos/errors` | `{"rate": 0..1}`: share of checkouts that fail |
| POST | `/chaos/latency` | `{"ms": 0..5000}`: latency added to every checkout |
| POST | `/chaos/unhealthy` | `{"enabled": true\|false}`: `/healthz` answers 503 |
| POST | `/chaos/reset` | Back to a healthy service |

Values outside these ranges, of the wrong JSON type (`"0.5"`, `true` for a number), extra fields or broken
JSON answer `400` and change nothing. Error messages name the field, never echo the input.

**The chaos state lives only in memory.** Restarting the process or the container
(`docker compose -f infra/docker-compose.yml --profile demo restart checkout-demo`) brings back a healthy
service. Nothing is written to disk.

The chaos is simulated: latency is an `asyncio.sleep` (no CPU, no memory) and errors are a random draw. There
is no real memory leak, CPU burn or crash. The chaos endpoints have no authentication: the port is published on
`127.0.0.1` only, for a local demo.

## Traffic

A background task runs the checkout logic `CHECKOUT_DEMO_TRAFFIC_RPS` times per second (default `5`, `0` turns
it off, at most `50`), without HTTP. The metrics keep moving without a separate load generator, and the chaos
switches apply to that traffic too. At most 100 checkouts are in flight; above that, new ones are dropped.

## Metrics

| Metric | Type | Meaning |
|--------|------|---------|
| `checkout_requests_total{outcome="success"\|"error"}` | counter | Checkouts by outcome. Both series exist from the start |
| `checkout_request_duration_seconds` | histogram | Checkout duration, including injected latency |
| `checkout_chaos_error_rate`, `checkout_chaos_latency_seconds`, `checkout_chaos_unhealthy` | gauge | The current switches, to see the chaos next to its effect |

The alert rules that use them are in `infra/prometheus/rules/checkout-demo.yml`.

## Development

```sh
cd apps/checkout-demo
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"     # Linux/macOS: .venv/bin/python
.venv/Scripts/python -m pytest
.venv/Scripts/python -m checkout_demo               # http://localhost:8090 (CHECKOUT_DEMO_PORT)
```
